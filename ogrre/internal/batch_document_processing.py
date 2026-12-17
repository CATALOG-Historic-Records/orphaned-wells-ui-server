import io
import copy
from collections import Counter
import logging
import mimetypes
import os
import time
from bson import ObjectId
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import NamedTuple

import fitz
from google.cloud import documentai
from PIL import Image

from ogrre.internal import document_ai_api
from ogrre.internal import storage_api
from ogrre.internal import util
from ogrre.internal.directory_upload import (
    BATCH_MAX_FILES,
    BATCH_MAX_FILE_SIZE,
    processing_record_id as _processing_record_id,
)
from ogrre.internal.whitespace_detector import detect_whitespace_from_bytes

_log = logging.getLogger(__name__)

# https://cloud.google.com/document-ai/docs/file-types
VALID_MIME_TYPES = {
    "application/pdf",
    "image/bmp",
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/tiff",
    "image/webp",
}

BATCH_SIZE = 1000
MAX_CONCURRENT_BATCH_LROS = 5
BATCH_LRO_TIMEOUT = int(os.getenv("DOCUMENT_AI_BATCH_TIMEOUT_SECONDS", "7200"))
BATCH_OUTPUT_PREFIX = os.getenv(
    "DOCUMENT_AI_BATCH_OUTPUT_PREFIX", "document_ai_batch_outputs"
)
DETECT_WHITESPACE = os.getenv("DETECT_WHITESPACE", "true").lower() in (
    "1",
    "true",
    "yes",
)
MONITORED_DUPLICATE_FIELD_KEYS = {
    field.strip().lower()
    for field in os.getenv(
        "DOCUMENT_AI_BATCH_DUPLICATE_FIELD_KEYS",
        "project_name,client_name,client_address",
    ).split(",")
    if field.strip()
}
LOG_BLOB_NAME_SAMPLE_LIMIT = int(
    os.getenv("DOCUMENT_AI_BATCH_LOG_BLOB_NAME_SAMPLE_LIMIT", "20")
)


class PreparedDocument(NamedTuple):
    source_uri: str
    record_id: str
    file_name: str
    gcs_document: documentai.GcsDocument


def _new_summary():
    return {
        "total_submitted": 0,
        "total_succeeded": 0,
        "total_failed": 0,
        "total_skipped_duplicates": 0,
        "failed_document_uris": [],
        "skipped_duplicate_uris": [],
    }


def _target_attribute_counts(attributes):
    counts = Counter()
    if not MONITORED_DUPLICATE_FIELD_KEYS:
        return counts

    for attribute in attributes or []:
        if not isinstance(attribute, dict):
            continue
        key = attribute.get("key")
        normalized_key = str(key).lower()
        if normalized_key not in MONITORED_DUPLICATE_FIELD_KEYS:
            continue
        counts[normalized_key] += 1
    return counts


def _target_attribute_duplicates(attributes):
    return {
        key: count
        for key, count in _target_attribute_counts(attributes).items()
        if count > 1
    }


def _sample_values(values, limit):
    values = list(values)
    if len(values) <= limit:
        return values
    return values[:limit] + [f"... {len(values) - limit} more"]


def _sample_blob_names(blobs):
    return _sample_values((blob.name for blob in blobs), LOG_BLOB_NAME_SAMPLE_LIMIT)


def _get_file_base_name(filename):
    return os.path.splitext(os.path.basename(str(filename or "")))[0]


def _get_gcs_document_source_filename(gcs_document):
    location = storage_api.parse_gcs_url(gcs_document.gcs_uri)
    return os.path.basename(location.blob_path)


def _get_gcs_document_base_name(gcs_document):
    return _get_file_base_name(_get_gcs_document_source_filename(gcs_document))


def _get_duplicate_file_bases(gcs_documents, rg_id=None, data_manager=None):
    if not data_manager or not rg_id or not gcs_documents:
        return set()

    source_filenames = [
        _get_gcs_document_source_filename(gcs_document)
        for gcs_document in gcs_documents
    ]
    return set(data_manager.checkIfRecordsExist(source_filenames, rg_id))


def create_batch_document_job(
    data_manager,
    rg_id,
    user_info,
    bucket_name,
    prefix="",
    output_bucket_name=None,
    output_prefix=None,
    run_cleaning_functions=True,
    prevent_duplicates=False,
):
    job = data_manager.createBatchProcessingJob(
        rg_id=rg_id,
        user_info=user_info,
        bucket_name=bucket_name,
        prefix=prefix,
        output_bucket_name=output_bucket_name,
        output_prefix=output_prefix,
        run_cleaning_functions=run_cleaning_functions,
        prevent_duplicates=prevent_duplicates,
    )
    return job["job_id"]


def get_batch_document_job(job_id, data_manager):
    return data_manager.getProcessingJob(job_id)


def get_gcs_path_document_summary(
    bucket_name,
    prefix="",
    rg_id=None,
    data_manager=None,
    prevent_duplicates=False,
):
    normalized_prefix = _normalize_prefix(prefix)
    batches = _create_gcs_document_batches(bucket_name, normalized_prefix, BATCH_SIZE)
    batch_documents = [_get_gcs_documents(batch) for batch in batches]
    all_documents = [
        gcs_document for documents in batch_documents for gcs_document in documents
    ]
    total_documents = len(all_documents)
    total_batches = len(batches)
    total_lro_waves = (
        total_batches + MAX_CONCURRENT_BATCH_LROS - 1
    ) // MAX_CONCURRENT_BATCH_LROS
    duplicate_file_bases = _get_duplicate_file_bases(all_documents, rg_id, data_manager)
    duplicate_document_count = sum(
        1
        for gcs_document in all_documents
        if _get_gcs_document_base_name(gcs_document) in duplicate_file_bases
    )
    non_duplicate_document_count = total_documents - duplicate_document_count
    non_duplicate_batches = sum(
        1
        for documents in batch_documents
        if any(
            _get_gcs_document_base_name(gcs_document) not in duplicate_file_bases
            for gcs_document in documents
        )
    )
    total_files_to_submit = (
        non_duplicate_document_count if prevent_duplicates else total_documents
    )
    total_batches_to_submit = (
        non_duplicate_batches if prevent_duplicates else total_batches
    )
    total_lro_waves_to_submit = (
        total_batches_to_submit + MAX_CONCURRENT_BATCH_LROS - 1
    ) // MAX_CONCURRENT_BATCH_LROS
    return {
        "bucketName": bucket_name,
        "prefix": prefix or "",
        "normalizedPrefix": normalized_prefix,
        "totalFiles": total_documents,
        "totalBatches": total_batches,
        "totalLroWaves": total_lro_waves,
        "duplicateFiles": sorted(duplicate_file_bases),
        "duplicateCount": duplicate_document_count,
        "nonDuplicateCount": non_duplicate_document_count,
        "totalFilesToSubmit": total_files_to_submit,
        "totalBatchesToSubmit": total_batches_to_submit,
        "totalLroWavesToSubmit": total_lro_waves_to_submit,
        "preventDuplicates": prevent_duplicates,
    }


def _set_job_fields(data_manager, job_id, **fields):
    return data_manager.updateProcessingJob(job_id, fields)


def _increment_job_summary(
    data_manager,
    job_id,
    total_submitted=0,
    total_succeeded=0,
    total_failed=0,
    total_skipped_duplicates=0,
    failed_document_uris=None,
    skipped_duplicate_uris=None,
):
    return data_manager.incrementProcessingJobSummary(
        job_id,
        total_submitted=total_submitted,
        total_succeeded=total_succeeded,
        total_failed=total_failed,
        total_skipped_duplicates=total_skipped_duplicates,
        failed_document_uris=failed_document_uris,
        skipped_duplicate_uris=skipped_duplicate_uris,
    )


def _increment_batches_completed(data_manager, job_id):
    return data_manager.incrementProcessingJobSummary(job_id, batches_completed=1)


def process_batch_document_job(job_id, data_manager, attempt=0):
    job = data_manager.claimProcessingJob(job_id, attempt)
    if job is None:
        existing_job = data_manager.getProcessingJob(job_id)
        if existing_job is None:
            raise ValueError(f"Batch document processing job not found: {job_id}")
        _log.info(
            "batch document worker skipped job_id=%s because status is %s",
            job_id,
            existing_job.get("status"),
        )
        return existing_job

    input_data = job["input"]
    options = job["options"]
    try:
        _process_batch_documents(
            job_id=job_id,
            rg_id=job["record_group_id"],
            user_info=job["request_user"],
            data_manager=data_manager,
            bucket_name=input_data["bucket_name"],
            prefix=input_data["prefix"],
            output_bucket_name=input_data["output_bucket_name"],
            output_prefix=input_data["output_prefix"],
            run_cleaning_functions=options["run_cleaning_functions"],
            prevent_duplicates=options["prevent_duplicates"],
            documents=input_data.get("documents"),
        )
        job = get_batch_document_job(job_id, data_manager)
        summary = job["summary"]
        status = "completed"
        if summary["total_failed"] > 0:
            status = "completed_with_errors"
        data_manager.completeProcessingJob(job_id, status, attempt=attempt)
    except Exception as e:
        _log.exception("batch document processing job failed")
        data_manager.completeProcessingJob(job_id, "error", error=e, attempt=attempt)
        raise


def _process_batch_documents(
    job_id,
    rg_id,
    user_info,
    data_manager,
    bucket_name,
    prefix="",
    output_bucket_name=None,
    output_prefix=None,
    run_cleaning_functions=True,
    prevent_duplicates=False,
    documents=None,
):
    if document_ai_api.DOCUMENT_AI_BACKEND != "google":
        raise ValueError("Batch Document AI processing requires the google backend")

    prefix = _normalize_prefix(prefix)
    if documents is not None:
        # Only finalized, immutable objects are admitted to directory jobs. Never
        # discover additional files by listing the staging prefix.
        for item in documents:
            storage_api.verify_directory_upload(bucket_name, item)
        batches = [
            documentai.BatchDocumentsInputConfig(
                gcs_documents=documentai.GcsDocuments(
                    documents=[
                        documentai.GcsDocument(
                            gcs_uri=f"gs://{bucket_name}/{item['object_name']}",
                            mime_type=item["content_type"],
                        )
                        for item in documents
                    ]
                )
            )
        ]
    else:
        batches = _create_gcs_document_batches(bucket_name, prefix, BATCH_SIZE)
    batch_documents = [_get_gcs_documents(batch) for batch in batches]
    all_documents = [
        gcs_document for documents in batch_documents for gcs_document in documents
    ]
    total_documents = len(all_documents)
    # Retried records belong to this job and are recovered before duplicate checks.
    duplicate_file_bases = _get_duplicate_file_bases(all_documents, rg_id, data_manager)
    duplicate_document_count = sum(
        1
        for gcs_document in all_documents
        if _get_gcs_document_base_name(gcs_document) in duplicate_file_bases
    )
    _set_job_fields(
        data_manager, job_id, batches_total=len(batches), file_count=total_documents
    )
    _increment_job_summary(data_manager, job_id, total_submitted=total_documents)
    _log.info(
        "batch document job started job_id=%s rg_id=%s bucket=%s prefix=%s "
        "output_bucket=%s output_prefix=%s batches=%s documents=%s "
        "prevent_duplicates=%s duplicate_documents=%s",
        job_id,
        rg_id,
        bucket_name,
        prefix,
        output_bucket_name,
        output_prefix,
        len(batches),
        total_documents,
        prevent_duplicates,
        duplicate_document_count,
    )

    if total_documents == 0:
        _log.info(f"no batch documents found in gs://{bucket_name}/{prefix}")
        return

    job = data_manager.getProcessingJob(job_id)
    processing_config = (job or {}).get(
        "processing_config"
    ) or data_manager.getRecordGroupProcessingConfig(rg_id, user_info)

    output_prefix = _normalize_output_prefix(output_prefix, rg_id, job_id)
    for wave_start in range(0, len(batches), MAX_CONCURRENT_BATCH_LROS):
        wave = batches[wave_start : wave_start + MAX_CONCURRENT_BATCH_LROS]
        with ThreadPoolExecutor(max_workers=len(wave)) as executor:
            future_to_batch = {}
            for offset, batch in enumerate(wave):
                batch_index = wave_start + offset
                future = executor.submit(
                    _process_one_batch,
                    job_id=job_id,
                    batch_index=batch_index,
                    input_config=batch,
                    rg_id=rg_id,
                    user_info=user_info,
                    data_manager=data_manager,
                    processor_id=processing_config["processor_id"],
                    model_id=processing_config["model_id"],
                    processor_attributes=processing_config["processor_attributes"],
                    using_default_processor=processing_config[
                        "using_default_processor"
                    ],
                    output_bucket_name=output_bucket_name,
                    output_prefix=output_prefix,
                    run_cleaning_functions=run_cleaning_functions,
                    prevent_duplicates=prevent_duplicates,
                    duplicate_file_bases=duplicate_file_bases,
                )
                future_to_batch[future] = batch
            for future in as_completed(future_to_batch):
                try:
                    partial_summary = future.result()
                except Exception as e:
                    _log.exception(f"batch worker failed unexpectedly: {e}")
                    documents = _get_gcs_documents(future_to_batch[future])
                    partial_summary = {
                        "total_succeeded": 0,
                        "total_failed": len(documents),
                        "total_skipped_duplicates": 0,
                        "failed_document_uris": [
                            document.gcs_uri for document in documents
                        ],
                        "skipped_duplicate_uris": [],
                    }
                _increment_job_summary(data_manager, job_id, **partial_summary)
                _increment_batches_completed(data_manager, job_id)


def _process_one_batch(
    job_id,
    batch_index,
    input_config,
    rg_id,
    user_info,
    data_manager,
    processor_id,
    model_id,
    processor_attributes,
    output_bucket_name,
    output_prefix,
    run_cleaning_functions=True,
    prevent_duplicates=False,
    duplicate_file_bases=None,
    using_default_processor=False,
):
    partial_summary = _new_summary()
    partial_summary.pop("total_submitted")
    duplicate_file_bases = duplicate_file_bases or set()

    prepared_documents = []
    job = data_manager.getProcessingJob(job_id)
    attempt = job.get("attempt", 0)
    manifest = {
        f"gs://{job['input']['bucket_name']}/{item['object_name']}": item
        for item in job["input"].get("documents", [])
    }
    for gcs_document in _get_gcs_documents(input_config):
        if manifest.get(gcs_document.gcs_uri, {}).get("skip_duplicate"):
            partial_summary["total_skipped_duplicates"] += 1
            partial_summary["skipped_duplicate_uris"].append(gcs_document.gcs_uri)
            continue
        record_id = _processing_record_id(job_id, gcs_document.gcs_uri)
        existing_record = data_manager.db.records.find_one({"_id": ObjectId(record_id)})
        if job["input"].get("records_initialized") and existing_record is None:
            # A user can delete a queued record before its worker starts.
            # Do not recreate a finalized record that was subsequently removed.
            _log.warning(
                "pending record was removed job_id=%s record_id=%s", job_id, record_id
            )
            partial_summary["total_failed"] += 1
            partial_summary["failed_document_uris"].append(gcs_document.gcs_uri)
            continue
        if existing_record and existing_record.get("status") == "digitized":
            partial_summary["total_succeeded"] += 1
            continue
        if (
            prevent_duplicates
            and existing_record is None
            and _get_gcs_document_base_name(gcs_document) in duplicate_file_bases
        ):
            _log.info(f"skipping duplicate batch document {gcs_document.gcs_uri}")
            partial_summary["total_skipped_duplicates"] += 1
            partial_summary["skipped_duplicate_uris"].append(gcs_document.gcs_uri)
            continue

        try:
            data_manager.recordProcessingJobProgress(job_id, "preparing_documents")
            prepared_documents.append(
                _prepare_document_for_batch(
                    gcs_document=gcs_document,
                    rg_id=rg_id,
                    user_info=user_info,
                    data_manager=data_manager,
                    job_id=job_id,
                    attempt=attempt,
                    manifest_item=manifest.get(gcs_document.gcs_uri),
                )
            )
            if prevent_duplicates:
                duplicate_file_bases.add(_get_gcs_document_base_name(gcs_document))
        except Exception as e:
            _log.exception(
                "unable to prepare batch document job_id=%s batch_index=%s "
                "source_uri=%s",
                job_id,
                batch_index,
                gcs_document.gcs_uri,
            )
            partial_summary["total_failed"] += 1
            partial_summary["failed_document_uris"].append(gcs_document.gcs_uri)

    if not prepared_documents:
        return partial_summary

    filtered_input_config = documentai.BatchDocumentsInputConfig(
        gcs_documents=documentai.GcsDocuments(
            documents=[prepared.gcs_document for prepared in prepared_documents]
        )
    )
    output_gcs_uri = _build_output_gcs_uri(
        output_bucket_name, output_prefix, batch_index
    )

    try:
        saved_operation = job.get("operations", {}).get(str(batch_index), {})
        if saved_operation.get("name") and not saved_operation.get("consumed"):
            operation = document_ai_api.get_batch_operation(saved_operation["name"])
        else:
            operation = document_ai_api.batch_process_documents(
                input_documents=filtered_input_config,
                output_gcs_uri=f"{output_gcs_uri.rstrip('/')}/attempt-{attempt}/",
                processor_id=processor_id,
                model_id=model_id,
            )
            data_manager.updateProcessingJob(
                job_id,
                {
                    f"operations.{batch_index}": {
                        "name": operation.operation.name,
                        "consumed": False,
                    }
                },
            )
        data_manager.recordProcessingJobProgress(job_id, "waiting_for_document_ai")
        operation.result(timeout=BATCH_LRO_TIMEOUT)
        metadata = operation.metadata
    except Exception as e:
        message = f"batch LRO failed for batch {batch_index}: {e}"
        _log.exception(message)
        for prepared in prepared_documents:
            _mark_record_error(
                data_manager,
                rg_id,
                prepared.record_id,
                prepared.file_name,
                message,
            )
            partial_summary["failed_document_uris"].append(prepared.source_uri)
        partial_summary["total_failed"] += len(prepared_documents)
        # A terminal failed operation can be resubmitted; an operation that is
        # still running must be reattached after a timeout or worker restart.
        if "operation" in locals():
            try:
                if operation.done() and operation.exception() is not None:
                    data_manager.updateProcessingJob(
                        job_id, {f"operations.{batch_index}.consumed": True}
                    )
            except Exception:
                _log.warning(
                    "unable to check final operation state job_id=%s batch=%s",
                    job_id,
                    batch_index,
                )
        return partial_summary

    if metadata.state != documentai.BatchProcessMetadata.State.SUCCEEDED:
        message = f"batch LRO ended in state {metadata.state}: {metadata.state_message}"
        _log.error(message)
        for prepared in prepared_documents:
            _mark_record_error(
                data_manager,
                rg_id,
                prepared.record_id,
                prepared.file_name,
                message,
            )
            partial_summary["failed_document_uris"].append(prepared.source_uri)
        partial_summary["total_failed"] += len(prepared_documents)
        data_manager.updateProcessingJob(
            job_id, {f"operations.{batch_index}.consumed": True}
        )
        return partial_summary

    data_manager.recordProcessingJobProgress(job_id, "saving_results")
    status_by_source = {
        status.input_gcs_source: status
        for status in metadata.individual_process_statuses
    }
    output_destination_counts = Counter(
        status.output_gcs_destination
        for status in metadata.individual_process_statuses
        if status.output_gcs_destination
    )
    duplicate_destinations = {
        destination: count
        for destination, count in output_destination_counts.items()
        if count > 1
    }
    if duplicate_destinations:
        _log.warning(
            "batch Document AI reported shared output destinations job_id=%s "
            "batch_index=%s destinations=%s",
            job_id,
            batch_index,
            duplicate_destinations,
        )

    for prepared in prepared_documents:
        process_status = status_by_source.get(prepared.source_uri)
        if process_status is None:
            message = "Document AI batch result missing individual process status"
            _log.error(f"{message}: {prepared.source_uri}")
            _mark_failed_document(
                partial_summary, prepared, data_manager, rg_id, message
            )
            continue

        if process_status.status.code != 0:
            message = process_status.status.message or "Document AI document failed"
            _log.error(f"Document AI failed for {prepared.source_uri}: {message}")
            _mark_failed_document(
                partial_summary, prepared, data_manager, rg_id, message
            )
            continue

        if not process_status.output_gcs_destination:
            message = "Document AI status missing output_gcs_destination"
            _log.error(f"{message}: {prepared.source_uri}")
            _mark_failed_document(
                partial_summary, prepared, data_manager, rg_id, message
            )
            continue

        try:
            attributes_list = _read_output_attributes(
                process_status.output_gcs_destination,
                using_default_processor=using_default_processor,
                job_id=job_id,
                batch_index=batch_index,
                record_id=prepared.record_id,
                source_uri=prepared.source_uri,
            )
            _update_record_with_attributes(
                data_manager=data_manager,
                user_info=user_info,
                rg_id=rg_id,
                record_id=prepared.record_id,
                file_name=prepared.file_name,
                processor_attributes=processor_attributes,
                attributes_list=attributes_list,
                run_cleaning_functions=run_cleaning_functions,
            )
            partial_summary["total_succeeded"] += 1
        except Exception as e:
            message = f"unable to handle Document AI output: {e}"
            _log.exception(f"{message}: {prepared.source_uri}")
            _mark_failed_document(
                partial_summary, prepared, data_manager, rg_id, message
            )

    data_manager.updateProcessingJob(
        job_id, {f"operations.{batch_index}.consumed": True}
    )
    return partial_summary


def _mark_failed_document(partial_summary, prepared, data_manager, rg_id, message):
    _mark_record_error(
        data_manager,
        rg_id,
        prepared.record_id,
        prepared.file_name,
        message,
    )
    partial_summary["total_failed"] += 1
    partial_summary["failed_document_uris"].append(prepared.source_uri)


def _prepare_document_for_batch(
    gcs_document, rg_id, user_info, data_manager, job_id, attempt=0, manifest_item=None
):
    source_uri = gcs_document.gcs_uri
    location = storage_api.parse_gcs_url(source_uri)
    source_filename = os.path.basename(location.blob_path)
    filename, file_ext = os.path.splitext(source_filename)
    mime_type = gcs_document.mime_type or mimetypes.guess_type(source_filename)[0]
    record_id = _processing_record_id(job_id, source_uri)

    try:
        if manifest_item:
            _, bucket = storage_api._get_bucket(bucket_name=location.bucket)
            source_bytes = bucket.blob(location.blob_path).download_as_bytes(
                if_generation_match=int(manifest_item["generation"]),
                timeout=60,
            )
        else:
            source_bytes = storage_api.download_file_bytes(
                location.blob_path, bucket_name=location.bucket
            )
        png_files = _convert_document_to_png_files(
            source_bytes=source_bytes,
            filename=filename,
            file_ext=file_ext,
            mime_type=mime_type,
        )
        image_file_names = [file_name for file_name, _ in png_files]
        file_name = image_file_names[0]
        new_record = {
            "record_group_id": rg_id,
            "name": filename,
            "filename": file_name,
            "api_number": _parse_api_number(filename),
            "contributor": user_info,
            "status": "processing",
            "review_status": "unreviewed",
            "original_filename": source_filename,
            "image_files": image_file_names,
            "processing_job_id": job_id,
            "processing_attempt": attempt,
            "processing_source_uri": source_uri,
        }
        data_manager.prepareProcessingRecord(record_id, new_record, user_info)
        _upload_png_files(rg_id, record_id, png_files)
        if DETECT_WHITESPACE:
            _update_whitespace_results(data_manager, record_id, png_files)
        return PreparedDocument(
            source_uri=source_uri,
            record_id=record_id,
            file_name=file_name,
            gcs_document=gcs_document,
        )
    except Exception as e:
        if data_manager.db.records.find_one({"_id": ObjectId(record_id)}, {"_id": 1}):
            _mark_record_error(
                data_manager,
                rg_id,
                record_id,
                f"{filename}.png",
                str(e),
            )
        raise


def _convert_document_to_png_files(source_bytes, filename, file_ext, mime_type):
    ext = file_ext.lower()
    if mime_type == "application/pdf" or ext == ".pdf":
        return _convert_pdf_bytes_to_png_files(source_bytes, filename)

    if mime_type == "image/png" or ext == ".png":
        return [(f"{filename}.png", source_bytes)]

    return [(f"{filename}.png", _convert_image_bytes_to_png(source_bytes))]


def _convert_pdf_bytes_to_png_files(source_bytes, filename):
    doc = fitz.open(stream=source_bytes, filetype="pdf")
    try:
        output_files = []
        dpi = 100
        mat = fitz.Matrix(4, 4)
        for i, page in enumerate(doc):
            pix = page.get_pixmap(matrix=mat, dpi=dpi)
            output_filename = f"{filename}.png"
            if i > 0:
                output_filename = f"{filename}_{i + 1}.png"
            output_files.append((output_filename, pix.tobytes("png")))
        if not output_files:
            raise ValueError("PDF contains no pages")
        return output_files
    finally:
        doc.close()


def _convert_image_bytes_to_png(source_bytes):
    image = Image.open(io.BytesIO(source_bytes))
    try:
        image.load()
        output_image = image
        if image.mode not in ("RGB", "RGBA", "L"):
            output_image = image.convert("RGB")
        output = io.BytesIO()
        output_image.save(output, format="PNG")
        return output.getvalue()
    finally:
        if "output_image" in locals() and output_image is not image:
            output_image.close()
        image.close()


def _upload_png_files(rg_id, record_id, png_files):
    _, bucket = storage_api._get_bucket(bucket_name=storage_api.BUCKET_NAME)
    for file_name, file_bytes in png_files:
        blob = bucket.blob(f"uploads/{rg_id}/{record_id}/{file_name}")
        blob.upload_from_string(file_bytes, content_type="image/png")


def _update_whitespace_results(data_manager, record_id, png_files):
    whitespace_results = []
    for _, file_bytes in png_files:
        try:
            result = detect_whitespace_from_bytes(file_bytes, min_whitespace_pct=99.99)
            whitespace_results.append(
                {
                    "is_mostly_whitespace": result.get("meets_threshold"),
                    "whitespace_pct": result.get("whitespace_pct"),
                    "threshold": result.get("threshold"),
                    "total_pixels": result.get("total_pixels"),
                    "white_pixels": result.get("white_pixels"),
                    "error": None,
                }
            )
        except Exception as e:
            whitespace_results.append(
                {
                    "is_mostly_whitespace": None,
                    "whitespace_pct": None,
                    "threshold": None,
                    "total_pixels": None,
                    "white_pixels": None,
                    "error": str(e),
                }
            )
    data_manager.updateRecordInternal(record_id, "image_whitespace", whitespace_results)


def _read_output_attributes(
    output_gcs_destination,
    using_default_processor=False,
    job_id=None,
    batch_index=None,
    record_id=None,
    source_uri=None,
):
    location = storage_api.parse_gcs_url(output_gcs_destination)
    _, bucket = storage_api._get_bucket(bucket_name=location.bucket)
    attributes_list = []
    raw_json_blobs = [
        blob
        for blob in bucket.list_blobs(prefix=location.blob_path)
        if _is_json_blob(blob)
    ]
    json_blobs = [
        blob
        for blob in raw_json_blobs
        if _is_blob_inside_output_destination(blob.name, location.blob_path)
    ]
    json_blobs.sort(key=lambda blob: blob.name)
    selected_blob_names = {blob.name for blob in json_blobs}
    ignored_blobs = [
        blob for blob in raw_json_blobs if blob.name not in selected_blob_names
    ]
    if not json_blobs:
        raise ValueError(
            f"no Document AI JSON output found at {output_gcs_destination}"
        )
    if ignored_blobs:
        _log.warning(
            "ignored sibling Document AI JSON blobs outside bounded destination "
            "job_id=%s batch_index=%s record_id=%s source_uri=%s "
            "output_gcs_destination=%s destination_blob_path=%s ignored_count=%s "
            "ignored_blob_names=%s selected_blob_names=%s",
            job_id,
            batch_index,
            record_id,
            source_uri,
            output_gcs_destination,
            location.blob_path,
            len(ignored_blobs),
            _sample_blob_names(ignored_blobs),
            _sample_blob_names(json_blobs),
        )

    for blob in json_blobs:
        document_json = blob.download_as_text()
        attributes_list.extend(
            document_ai_api.process_document_json(
                document_json,
                using_default_processor=using_default_processor,
            )
        )

    aggregate_duplicates = _target_attribute_duplicates(attributes_list)
    if aggregate_duplicates:
        _log.warning(
            "Document AI output contains repeated monitored fields "
            "job_id=%s batch_index=%s record_id=%s source_uri=%s "
            "output_gcs_destination=%s selected_json_count=%s duplicate_counts=%s",
            job_id,
            batch_index,
            record_id,
            source_uri,
            output_gcs_destination,
            len(json_blobs),
            aggregate_duplicates,
        )
    return attributes_list


def _is_json_blob(blob):
    return blob.name.endswith(".json") or blob.content_type == "application/json"


def _is_blob_inside_output_destination(blob_name, destination_blob_path):
    destination_blob_path = destination_blob_path.strip("/")
    if not destination_blob_path:
        return True
    if destination_blob_path.endswith(".json"):
        return blob_name == destination_blob_path
    return (
        blob_name == destination_blob_path
        or blob_name.startswith(f"{destination_blob_path}/")
        or blob_name == f"{destination_blob_path}.json"
    )


def _update_record_with_attributes(
    data_manager,
    rg_id,
    record_id,
    file_name,
    processor_attributes,
    attributes_list,
    run_cleaning_functions=True,
    user_info=None,
):
    if not processor_attributes:
        processor_attributes = []
    processor_attributes = copy.deepcopy(processor_attributes)
    if run_cleaning_functions:
        processor_attributes_dictionary = util.convert_processor_attributes_to_dict(
            processor_attributes
        )

    sorted_attributes_list, _ = util.sortRecordAttributes(
        attributes_list, {"attributes": processor_attributes}, keep_all_attributes=True
    )
    if run_cleaning_functions:
        for attribute in sorted_attributes_list:
            util.cleanRecordAttribute(
                processor_attributes=processor_attributes_dictionary,
                attribute=attribute,
            )

    final_duplicate_targets = _target_attribute_duplicates(sorted_attributes_list)
    if final_duplicate_targets:
        _log.warning(
            "batch record attributes contain repeated monitored fields before db "
            "update record_id=%s file_name=%s duplicate_counts=%s",
            record_id,
            file_name,
            final_duplicate_targets,
        )

    record = {
        "record_group_id": rg_id,
        "attributesList": sorted_attributes_list,
        "filename": file_name,
        "status": "digitized",
    }
    data_manager.updateRecord(
        record_id,
        record,
        update_type="record",
        forceUpdate=True,
        calling_function="batch_process_document",
        user_info=user_info,
    )
    _log.info(f"updated batch record in db: {record_id}")


def _mark_record_error(data_manager, rg_id, record_id, file_name, error_message):
    record = {
        "record_group_id": rg_id,
        "filename": file_name,
        "status": "error",
        "error_message": error_message,
    }
    data_manager.updateRecord(
        record_id,
        record,
        update_type="record",
        forceUpdate=True,
        calling_function="batch_process_document",
    )


def _get_gcs_documents(input_config):
    return list(input_config.gcs_documents.documents)


def _create_gcs_document_batches(bucket_name, prefix, batch_size):
    if batch_size > BATCH_MAX_FILES:
        raise ValueError(
            "Batch size must be less than "
            f"{BATCH_MAX_FILES}. "
            f"You provided {batch_size}."
        )

    _, bucket = storage_api._get_bucket(bucket_name=bucket_name)
    batches = []
    batch = []

    for blob in bucket.list_blobs(prefix=prefix):
        if blob.name.endswith("/"):
            continue

        content_type = blob.content_type or mimetypes.guess_type(blob.name)[0]
        if content_type not in VALID_MIME_TYPES:
            _log.info(
                "skipping batch file with invalid MIME type: %s (%s)",
                blob.name,
                content_type,
            )
            continue

        if int(blob.size or 0) > BATCH_MAX_FILE_SIZE:
            _log.info(
                "skipping batch file over size limit: %s (%s bytes)",
                blob.name,
                blob.size,
            )
            continue

        batch.append(
            documentai.GcsDocument(
                gcs_uri=f"gs://{bucket_name}/{blob.name}",
                mime_type=content_type,
            )
        )
        if len(batch) == batch_size:
            batches.append(
                documentai.BatchDocumentsInputConfig(
                    gcs_documents=documentai.GcsDocuments(documents=batch)
                )
            )
            batch = []

    if batch:
        batches.append(
            documentai.BatchDocumentsInputConfig(
                gcs_documents=documentai.GcsDocuments(documents=batch)
            )
        )

    return batches


def _normalize_prefix(prefix):
    if not prefix:
        return ""
    normalized_prefix = prefix.strip().lstrip("/")
    if not normalized_prefix or normalized_prefix.endswith("/"):
        return normalized_prefix
    return f"{normalized_prefix}/"


def _normalize_output_prefix(output_prefix, rg_id, job_id):
    if output_prefix:
        return output_prefix.strip("/")
    return f"{BATCH_OUTPUT_PREFIX}/{rg_id}/{job_id}"


def _build_output_gcs_uri(bucket_name, output_prefix, batch_index):
    return f"gs://{bucket_name}/{output_prefix}/batch_{batch_index}/"


def _parse_api_number(filename):
    try:
        return int(filename.split("_")[0])
    except Exception:
        _log.info("unable to parse api number")
        return None


def resolve_splitter_bucket(bucket_name=None):
    """Resolve splitter GCS bucket: explicit bucket_name -> SPLITTER_BUCKET_NAME -> COLLABORATOR."""
    resolved = (
        (bucket_name or "").strip()
        or os.getenv("SPLITTER_BUCKET_NAME", "").strip()
        or os.getenv("COLLABORATOR", "").strip()
    )
    if not resolved:
        raise ValueError(
            "Splitter bucket name could not be resolved; set SPLITTER_BUCKET_NAME or COLLABORATOR."
        )
    return resolved


def resolve_splitter_group(group_name=None):
    """Resolve splitter group subfolder: explicit group_name -> SPLITTER_GROUP_NAME -> None."""
    if group_name is not None:
        cleaned = group_name.strip("/")
        return cleaned or None
    env_group = os.getenv("SPLITTER_GROUP_NAME", "").strip().strip("/")
    return env_group or None


def _build_splitter_output_zip(
    local_out_dir,
    valid_files,
    resolved_bucket,
    resolved_group,
    processor_name,
    processor_id,
    processor_version_id,
    file_extension,
    zip_path,
    storage_service_key=None,
):
    """Build a ZIP archive organized into <doc_type>/ folders for the split outputs
    of `valid_files`, preserving whatever classification label the splitter assigned.
    """
    import json
    import zipfile
    from collections import defaultdict
    from pathlib import Path

    results_dir = Path(local_out_dir)
    json_by_stem = {p.stem: p for p in results_dir.rglob("*.json")}

    document_type_counts = defaultdict(int)
    archived_files = []
    missing_blobs = []

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for uploaded_name in valid_files:
            orig_stem = Path(uploaded_name).stem
            json_path = json_by_stem.get(orig_stem)
            if not json_path or not json_path.is_file():
                _log.warning(
                    "No splitter JSON output found in %s for uploaded file '%s'",
                    local_out_dir,
                    uploaded_name,
                )
                continue

            with open(json_path, "r", encoding="utf-8") as jf:
                splitter_results = json.load(jf)

            if not isinstance(splitter_results, dict):
                continue

            doc_type_counter = defaultdict(int)
            for doc_info in splitter_results.values():
                if not isinstance(doc_info, dict) or "type" not in doc_info:
                    continue
                doc_type = str(doc_info["type"])
                doc_type_counter[doc_type] += 1
                occurrence_num = doc_type_counter[doc_type]

                output_filename = (
                    f"{orig_stem}_{doc_type}_{occurrence_num:04d}{file_extension}"
                )
                if resolved_group:
                    gcs_blob_path = (
                        f"Split Documents/{resolved_group}/{processor_name}/"
                        f"{doc_type}/{output_filename}"
                    )
                else:
                    gcs_blob_path = (
                        f"Split Documents/{processor_name}/{doc_type}/{output_filename}"
                    )

                try:
                    pdf_bytes = storage_api.download_file_bytes(
                        gcs_blob_path,
                        bucket_name=resolved_bucket,
                        storage_service_key=storage_service_key,
                    )
                except Exception as err:
                    _log.warning(
                        "Unable to fetch split blob gs://%s/%s for ZIP archive: %s",
                        resolved_bucket,
                        gcs_blob_path,
                        err,
                    )
                    missing_blobs.append(f"gs://{resolved_bucket}/{gcs_blob_path}")
                    continue

                archive_path = f"{doc_type}/{output_filename}"
                zf.writestr(archive_path, pdf_bytes)
                document_type_counts[doc_type] += 1
                archived_files.append(
                    {
                        "source_file": uploaded_name,
                        "doc_type": doc_type,
                        "archive_path": archive_path,
                        "gcs_uri": f"gs://{resolved_bucket}/{gcs_blob_path}",
                        "start_page": doc_info.get("start_page"),
                        "end_page": doc_info.get("end_page"),
                    }
                )

        summary = {
            "processor_name": processor_name,
            "processor_id": processor_id,
            "processor_version_id": processor_version_id,
            "bucket_name": resolved_bucket,
            "group_name": resolved_group,
            "uploaded_files": list(valid_files),
            "total_output_files": len(archived_files),
            "document_type_counts": dict(document_type_counts),
            "files": archived_files,
            "missing_blobs": missing_blobs,
        }
        zf.writestr("split_summary.json", json.dumps(summary, indent=2))

    return summary


def run_splitter_document_processor(
    uploaded_filenames,
    splitter_processor,
    bucket_name=None,
    group_name=None,
    job_id=None,
    dm=None,
):
    """
    Runs GoogleDocumentProcessor from the installed ogrre-split package
    exclusively on the newly uploaded files (files_to_run=uploaded_filenames,
    require_explicit_files=True), ignoring all previously uploaded files in the bucket.
    Packages the newly split PDFs into a downloadable ZIP organized by splitter label.
    """
    import datetime
    import tempfile

    if dm is None and job_id:
        from ogrre.internal.data_manager import data_manager as dm

    def _update_job(updates):
        if job_id and dm is not None:
            try:
                dm.updateSplitterJob(job_id, updates)
            except Exception as err:
                _log.warning("Failed to update splitter job %s: %s", job_id, err)

    try:
        from ogrre_split.google_document_processor import GoogleDocumentProcessor
        from ogrre.internal.document_ai_client import (
            _resolve_document_ai_service_account_path,
        )

        valid_files = [
            os.path.basename(f.strip())
            for f in (uploaded_filenames or [])
            if isinstance(f, str) and f.strip()
        ]
        if not valid_files:
            raise ValueError(
                "uploaded_filenames must be a non-empty list of filenames to run the splitter processor."
            )

        project_id = str(os.getenv("PROJECT_ID") or "").strip()
        if not project_id:
            raise ValueError(
                "PROJECT_ID environment variable is required to run the splitter processor."
            )
        location = str(os.getenv("LOCATION") or "us").strip()

        credential_path = (
            _resolve_document_ai_service_account_path()
            or storage_api._resolve_service_account_path()
            or ""
        )
        if credential_path and not os.path.isfile(credential_path):
            credential_path = ""

        resolved_bucket = resolve_splitter_bucket(bucket_name)
        resolved_group = resolve_splitter_group(group_name)

        file_extension = os.getenv("SPLITTER_FILE_EXTENSION", ".pdf").strip() or ".pdf"
        max_batch_size = int(os.getenv("SPLITTER_MAX_BATCH_SIZE", "5000"))
        field_mask = (
            os.getenv("SPLITTER_FIELD_MASK", "text,entities,pages.pageNumber").strip()
            or "text,entities,pages.pageNumber"
        )

        processor_name = str(
            (splitter_processor or {}).get("Processor Name")
            or (splitter_processor or {}).get("name")
            or ""
        ).strip()
        processor_id = str(
            (splitter_processor or {}).get("Processor ID")
            or (splitter_processor or {}).get("processorId")
            or ""
        ).strip()
        processor_version_id = str(
            (splitter_processor or {}).get("Model ID")
            or (splitter_processor or {}).get("modelId")
            or ""
        ).strip()
        processor_labels = (splitter_processor or {}).get("processor_labels") or []

        if not processor_name:
            raise ValueError("Splitter processor is missing a Processor Name.")
        if not processor_id:
            raise ValueError(
                f"Splitter processor '{processor_name}' is missing a Processor ID."
            )

        _update_job({"status": "processing", "error": None})

        _log.info(
            "Starting GoogleDocumentProcessor splitter '%s' (id=%s, version=%s) on bucket='%s', group='%s' for explicit files=%s",
            processor_name,
            processor_id,
            processor_version_id,
            resolved_bucket,
            resolved_group,
            valid_files,
        )

        zip_storage_key = None
        zip_filename = None
        expires_at = None
        summary = {
            "total_output_files": 0,
            "document_type_counts": {},
        }

        with tempfile.TemporaryDirectory(prefix="ogrre_splitter_") as local_out_dir:
            doc_processor = GoogleDocumentProcessor(
                name="OGRRESplitterProcessor",
                credential_path=credential_path,
                project_id=project_id,
                bucket_name=resolved_bucket,
                processor_name=processor_name,
                processor_id=processor_id,
                processor_version_id=processor_version_id,
                group_name=resolved_group,
                processor_type="splitter",
                file_extension=file_extension,
                location=location,
                use_preprocessed_docs=False,
                max_batch_size=max_batch_size,
                local_out_dir=local_out_dir,
                prev_processor_name=None,
                label_from_prev_processor=None,
                files_to_run=valid_files,
                files_to_skip=None,
                require_explicit_files=True,
                update_files_to_skip_by_local=False,
                update_files_to_skip_by_cloud=False,
                field_mask=field_mask,
                processor_labels=processor_labels,
                configure_root_logger=False,
            )

            doc_processor.batch_process_documents_with_auto_batching(
                deactivate_processor=True,
                require_explicit_files=True,
            )
            doc_processor.split_documents(require_explicit_files=True)

            if job_id:
                timestamp = datetime.datetime.now(datetime.timezone.utc).strftime(
                    "%Y%m%d_%H%M%S"
                )
                zip_filename = f"{processor_name}_split_{timestamp}.zip"
                local_zip_path = os.path.join(local_out_dir, zip_filename)
                summary = _build_splitter_output_zip(
                    local_out_dir=local_out_dir,
                    valid_files=valid_files,
                    resolved_bucket=resolved_bucket,
                    resolved_group=resolved_group,
                    processor_name=processor_name,
                    processor_id=processor_id,
                    processor_version_id=processor_version_id,
                    file_extension=file_extension,
                    zip_path=local_zip_path,
                    storage_service_key=credential_path or None,
                )
                zip_storage_key = storage_api.get_export_storage_key(
                    f"splitter_{job_id}", zip_filename
                )
                storage_api.upload_export_artifact(local_zip_path, zip_storage_key)
                ttl_seconds = int(os.getenv("SPLITTER_ZIP_TTL_SECONDS", "86400"))
                expires_at = time.time() + ttl_seconds

        _update_job(
            {
                "status": "completed",
                "total_output_files": summary.get("total_output_files", 0),
                "document_type_counts": summary.get("document_type_counts", {}),
                "zip_storage_key": zip_storage_key,
                "zip_filename": zip_filename,
                "completed_at": time.time(),
                "expires_at": expires_at,
                "error": None,
            }
        )

        _log.info(
            "Completed GoogleDocumentProcessor splitter '%s' for files=%s (outputs=%s)",
            processor_name,
            valid_files,
            summary.get("total_output_files", 0),
        )
        return {
            "job_id": job_id,
            "processor_name": processor_name,
            "processor_id": processor_id,
            "processor_version_id": processor_version_id,
            "bucket_name": resolved_bucket,
            "group_name": resolved_group,
            "files_processed": valid_files,
            "total_output_files": summary.get("total_output_files", 0),
            "document_type_counts": summary.get("document_type_counts", {}),
            "zip_storage_key": zip_storage_key,
            "zip_filename": zip_filename,
        }
    except Exception as exc:
        _log.exception("Splitter job %s failed: %s", job_id, exc)
        _update_job(
            {
                "status": "failed",
                "error": str(exc),
                "completed_at": time.time(),
            }
        )
        raise

