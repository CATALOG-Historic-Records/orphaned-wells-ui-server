import os
import logging
import aiofiles
import requests
import secrets
import time
import json
from fastapi import (
    Request,
    APIRouter,
    HTTPException,
    File,
    Form,
    UploadFile,
    BackgroundTasks,
    Depends,
    Query,
)
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.security import OAuth2PasswordBearer
from starlette.concurrency import run_in_threadpool
from typing import Optional
from urllib.parse import urlsplit

from ogrre.internal.data_manager import DEFAULT_UNAUTHENTICATED_TEAM, data_manager
from ogrre.internal.schema_validation import SchemaError
from ogrre.internal.image_handling import (
    process_document,
    process_zip,
    convert_pdf,
    convert_tiff,
    deployProcessor,
    undeployProcessor,
    check_if_processor_is_deployed,
)
from ogrre.internal import (
    batch_document_processing,
    storage_api,
    directory_upload,
    document_ai_api,
    auth,
)
from ogrre.internal.processing_job_runner import (
    dispatch_batch_processing_job,
    dispatch_splitter_job,
    reconcile_processing_job,
    processing_worker_has_stopped,
)
from ogrre.internal.export_job_runner import (
    dispatch_export_job,
    reconcile_export_job,
)
import ogrre.internal.util as util
from ogrre.internal.identity_provider import (
    IdentityProviderError,
    build_identity_provider,
    get_bearer_or_session_token,
)

_log = logging.getLogger(__name__)

REQUIRE_AUTH = os.getenv("REQUIRE_AUTH", "true").lower() in ("1", "true", "yes")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token", auto_error=False)
identity_provider = build_identity_provider()
COOKIE_DOMAIN = os.getenv("SESSION_COOKIE_DOMAIN") or None
COOKIE_SECURE = os.getenv("SESSION_COOKIE_SECURE", "true").lower() in (
    "1",
    "true",
    "yes",
)
COOKIE_SAMESITE = os.getenv("SESSION_COOKIE_SAMESITE", "lax")
ACCESS_COOKIE = "ogrre_session"
REFRESH_COOKIE = "ogrre_refresh_session"
PROVIDER_COOKIE = "ogrre_auth_provider"
CSRF_COOKIE = "ogrre_csrf"
CSRF_HEADER = "X-CSRF-Token"
ANONYMOUS_TEAM_COOKIE = "ogrre_anonymous_team"
ANONYMOUS_COLLABORATOR_COOKIE = "ogrre_anonymous_collaborator"
COOKIE_MAX_AGE_SECONDS = int(os.getenv("SESSION_COOKIE_MAX_AGE_SECONDS", "3600"))
REFRESH_COOKIE_MAX_AGE_SECONDS = int(
    os.getenv("REFRESH_COOKIE_MAX_AGE_SECONDS", "2592000")
)
ROLE_CATEGORIES = {"system", "team"}


def schema_operation(handler, *args, **kwargs):
    try:
        return handler(*args, **kwargs)
    except PermissionError as error:
        raise HTTPException(403, detail=str(error))
    except SchemaError as error:
        raise HTTPException(error.status_code, detail=str(error))
    except (ValueError, UnicodeDecodeError) as error:
        raise HTTPException(400, detail=str(error))


async def schema_request_body(request, max_bytes=None):
    try:
        if max_bytes is None:
            body = await request.json()
        else:
            payload = bytearray()
            async for chunk in request.stream():
                if len(payload) + len(chunk) > max_bytes:
                    raise HTTPException(
                        413, detail="Schema preview request is too large."
                    )
                payload.extend(chunk)
            body = json.loads(payload)
    except ValueError:
        raise HTTPException(400, detail="A JSON object is required.")
    if not isinstance(body, dict):
        raise HTTPException(400, detail="A JSON object is required.")
    return body


def anonymous_user(
    default_team: Optional[str] = None, collaborator: Optional[str] = None
):
    return {
        "email": "anonymous",
        "roles": {},
        "permissions": [],
        "anonymous": True,
        "default_team": default_team or DEFAULT_UNAUTHENTICATED_TEAM["name"],
        "collaborator": data_manager.getCollaboratorForUser(
            {"collaborator": collaborator}
        ),
    }


def require_authenticated_admin_route():
    if not REQUIRE_AUTH:
        raise HTTPException(
            status_code=403,
            detail="This route is disabled when authentication is disabled.",
        )


def validate_role_categories(role_categories):
    if not isinstance(role_categories, list):
        raise HTTPException(
            status_code=400,
            detail="role_categories must be a list",
        )

    normalized_categories = []
    for role_category in role_categories:
        if role_category not in ROLE_CATEGORIES:
            raise HTTPException(
                status_code=400,
                detail="role_categories must contain only: system, team",
            )
        if role_category not in normalized_categories:
            normalized_categories.append(role_category)
    return normalized_categories


def require_role_category_access(user_info, role_categories):
    if "system" in role_categories:
        permission = "system_administration"
        detail = "You are not authorized to manage system roles. Please contact a system administrator."
    else:
        permission = "manage_team"
        detail = "You are not authorized to manage team roles. Please contact a team lead or project manager."

    if not data_manager.hasPermission(user_info["email"], permission):
        raise HTTPException(403, detail=detail)


def _build_auth_failure(
    detail_key: str,
    message: str,
    help_url: Optional[str] = None,
    help_label: Optional[str] = None,
):
    failure = {
        "error": "authorization_failed",
        "detail_key": detail_key,
        "message": message,
    }
    if help_url:
        failure["help_url"] = help_url
    if help_label:
        failure["help_label"] = help_label
    return failure


def _set_csrf_cookie(response: JSONResponse, csrf_token: Optional[str] = None) -> str:
    csrf_token = csrf_token or secrets.token_urlsafe(32)
    response.set_cookie(
        key=CSRF_COOKIE,
        value=csrf_token,
        httponly=False,
        secure=COOKIE_SECURE,
        samesite=COOKIE_SAMESITE,
        max_age=REFRESH_COOKIE_MAX_AGE_SECONDS,
        domain=COOKIE_DOMAIN,
        path="/",
    )
    response.headers[CSRF_HEADER] = csrf_token
    return csrf_token


def _get_anonymous_team_from_request(request: Request) -> str:
    team = (request.cookies.get(ANONYMOUS_TEAM_COOKIE) or "").strip()
    if team and team in data_manager.fetchTeams():
        return team
    return DEFAULT_UNAUTHENTICATED_TEAM["name"]


def _get_anonymous_collaborator_from_request(request: Request) -> str:
    collaborator = (request.cookies.get(ANONYMOUS_COLLABORATOR_COOKIE) or "").strip()
    return data_manager.getCollaboratorForUser({"collaborator": collaborator})


def _get_anonymous_user_from_request(request: Request):
    return anonymous_user(
        _get_anonymous_team_from_request(request),
        _get_anonymous_collaborator_from_request(request),
    )


def _set_anonymous_team_cookie(response: JSONResponse, team: str):
    response.set_cookie(
        key=ANONYMOUS_TEAM_COOKIE,
        value=team,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite=COOKIE_SAMESITE,
        max_age=REFRESH_COOKIE_MAX_AGE_SECONDS,
        domain=COOKIE_DOMAIN,
        path="/",
    )


def _set_anonymous_collaborator_cookie(response: JSONResponse, collaborator: str):
    response.set_cookie(
        key=ANONYMOUS_COLLABORATOR_COOKIE,
        value=collaborator,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite=COOKIE_SAMESITE,
        max_age=REFRESH_COOKIE_MAX_AGE_SECONDS,
        domain=COOKIE_DOMAIN,
        path="/",
    )


def _set_auth_cookies(
    response: JSONResponse,
    id_token_value: str,
    refresh_token_value: Optional[str],
    provider: Optional[str] = None,
):
    response.set_cookie(
        key=ACCESS_COOKIE,
        value=id_token_value,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite=COOKIE_SAMESITE,
        max_age=COOKIE_MAX_AGE_SECONDS,
        domain=COOKIE_DOMAIN,
        path="/",
    )
    if refresh_token_value:
        response.set_cookie(
            key=REFRESH_COOKIE,
            value=refresh_token_value,
            httponly=True,
            secure=COOKIE_SECURE,
            samesite=COOKIE_SAMESITE,
            max_age=REFRESH_COOKIE_MAX_AGE_SECONDS,
            domain=COOKIE_DOMAIN,
            path="/",
        )
    if provider:
        response.set_cookie(
            key=PROVIDER_COOKIE,
            value=provider,
            httponly=True,
            secure=COOKIE_SECURE,
            samesite=COOKIE_SAMESITE,
            max_age=REFRESH_COOKIE_MAX_AGE_SECONDS,
            domain=COOKIE_DOMAIN,
            path="/",
        )
    _set_csrf_cookie(response)


def _cookie_delete_domains(request: Optional[Request] = None) -> list[str]:
    domains: list[str] = []
    if COOKIE_DOMAIN:
        domains.append(COOKIE_DOMAIN)

    request_host = request.url.hostname if request else None
    if request_host:
        domains.append(request_host)
        if request_host.endswith(".uow-carbon.org"):
            domains.extend([".uow-carbon.org", "uow-carbon.org"])

    unique_domains: list[str] = []
    for domain in domains:
        if domain and domain not in unique_domains:
            unique_domains.append(domain)
    return unique_domains


def _clear_auth_cookies(response: JSONResponse, request: Optional[Request] = None):
    # Clear host-only cookies and the domain cookies we may have used during rollout.
    for cookie_name in (ACCESS_COOKIE, REFRESH_COOKIE, CSRF_COOKIE, PROVIDER_COOKIE):
        response.delete_cookie(
            cookie_name,
            path="/",
            secure=COOKIE_SECURE,
            samesite=COOKIE_SAMESITE,
        )
        for domain in _cookie_delete_domains(request):
            response.delete_cookie(
                cookie_name,
                domain=domain,
                path="/",
                secure=COOKIE_SECURE,
                samesite=COOKIE_SAMESITE,
            )


def _is_csrf_exempt_path(path: str) -> bool:
    normalized_path = path.rstrip("/") or "/"
    return normalized_path in {
        "/token",
        "/auth_providers",
        "/auth_login",
        "/auth_refresh",
        "/check_auth",
        "/logout",
    }


def _resolve_user_email(user_info: dict) -> str:
    email = (user_info.get("email") or "").strip().lower()
    orcid_emails = user_info.get("orcid_emails") or []
    if orcid_emails and (not email or data_manager.getUser(email) is None):
        for candidate in orcid_emails:
            normalized = (candidate or "").strip().lower()
            if normalized and data_manager.getUser(normalized) is not None:
                email = normalized
                break
    if not email and user_info.get("sub"):
        linked_user = data_manager.getUserBySub(user_info["sub"])
        if linked_user and linked_user.get("email"):
            email = (linked_user.get("email") or "").strip().lower()
    if not email and user_info.get("eppn"):
        eppn = (user_info.get("eppn") or "").strip().lower()
        if "@" in eppn and data_manager.getUser(eppn) is not None:
            email = eppn
    user_info["email"] = email
    return email


def csrf_protect(request: Request):
    if not REQUIRE_AUTH:
        return
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    if _is_csrf_exempt_path(request.url.path):
        return

    csrf_cookie = request.cookies.get(CSRF_COOKIE)
    csrf_header = request.headers.get(CSRF_HEADER)
    if not csrf_cookie or not csrf_header or csrf_cookie != csrf_header:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "csrf_validation_failed",
                "message": "Missing or invalid CSRF token.",
            },
        )


router = APIRouter(
    prefix="",
    tags=["uow"],
    responses={404: {"description": "route not found"}},
    dependencies=[Depends(csrf_protect)],
)


@router.get("/auth_providers")
def get_auth_providers():
    """Return enabled authentication providers and public OIDC client config."""
    if hasattr(identity_provider, "get_enabled_providers"):
        return identity_provider.get_enabled_providers()
    return {
        "google": {"enabled": True, "client_id": ""},
        "cilogon": {"enabled": False, "client_id": ""},
    }


@router.post("/token")
def authenticate(request: Request, token: str = Depends(oauth2_scheme)):
    """Authenticate API calls; required as a dependency for other API calls.

    Args:
        id_token: token provided upon signin

    Returns:
        user account information
    """
    token_to_verify = get_bearer_or_session_token(request, token)
    if token_to_verify and token_to_verify.startswith("ogrre_"):
        try:
            return data_manager.authenticateApiKey(token_to_verify)
        except Exception as e:
            _log.info(f"unable to authenticate api key: {e}")
            raise HTTPException(status_code=401, detail=f"unable to authenticate: {e}")
    if not REQUIRE_AUTH:
        return _get_anonymous_user_from_request(request)
    if not token_to_verify:
        raise HTTPException(status_code=401, detail="missing authentication token")
    try:
        user_info = identity_provider.verify_id_token(token_to_verify)
        _resolve_user_email(user_info)
        return user_info
    except Exception as e:
        _log.info(f"unable to authenticate: {e}")
        raise HTTPException(status_code=401, detail=f"unable to authenticate: {e}")


@router.post("/auth_login")
async def auth_login(request: Request):
    """Authorize OGRRE account.

    Args:
        code: authorization code string or {"code": str, "provider": str, "redirect_uri": str}

    Returns:
        login status, provider, and normalized email
    """
    if not REQUIRE_AUTH:
        response = JSONResponse(
            {
                "id_token": "anonymous",
                "access_token": "",
                "refresh_token": "",
            }
        )
        _set_auth_cookies(response, "anonymous", "")
        return response

    payload = await request.json()
    provider = None
    redirect_uri = None
    if isinstance(payload, str):
        code = payload
    elif isinstance(payload, dict):
        code = payload.get("code")
        provider = payload.get("provider")
        redirect_uri = payload.get("redirect_uri")
    else:
        raise HTTPException(status_code=400, detail="authorization code is required")

    if not code or not isinstance(code, str):
        raise HTTPException(status_code=400, detail="authorization code is required")

    try:
        try:
            auth_result = identity_provider.exchange_authorization_code(
                code, redirect_uri=redirect_uri, provider=provider
            )
        except TypeError:
            auth_result = identity_provider.exchange_authorization_code(code)
        user_info = auth_result.user_info
    except IdentityProviderError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))

    email = _resolve_user_email(user_info)

    if not email:
        _log.info("User account does not provide email")
        data_manager.recordHistory(
            "login",
            user=user_info.get("sub") or "unknown",
            notes="denied access",
        )
        raise HTTPException(
            status_code=403,
            detail=_build_auth_failure(
                "missing_email",
                "Your identity is not associated with an email. If signing in with ORCID, open 'View my ORCID record' (orcid.org/my-orcid), click the edit pencil icon in the 'Emails & domains' section on the left sidebar, and set your verified email visibility to 'Everyone' (Public).",
                help_url="https://support.orcid.org/hc/en-us/articles/360006897614-Visibility-settings",
                help_label="View ORCID visibility settings documentation",
            ),
        )

    user = data_manager.getUser(email)
    if user is None:
        _log.info(f"user {email} is not found in database")
        data_manager.recordHistory("login", email, notes="denied access")
        raise HTTPException(
            status_code=403,
            detail=_build_auth_failure(
                "account_not_registered",
                "This account is not registered for this application. Please login with a different account or contact the development team to gain access.",
            ),
        )

    authorized = util.validateUser(user)
    if not authorized:
        _log.info("user is not authorized")
        data_manager.recordHistory("login", email, notes="denied access")
        raise HTTPException(
            status_code=403,
            detail=_build_auth_failure(
                "account_not_authorized",
                "Your account does not currently have a valid role assignment.",
            ),
        )
    data_manager.recordHistory("login", email)
    data_manager.updateUserObject(user_info)
    response = JSONResponse(
        {
            "status": "ok",
            "provider": auth_result.provider,
            "email": email,
        }
    )
    _set_auth_cookies(
        response,
        auth_result.id_token,
        auth_result.refresh_token,
        provider=auth_result.provider,
    )
    return response


@router.post("/auth_refresh")
def auth_refresh(request: Request):
    """Refresh user tokens.

    Args:
        refresh_token: refresh token provided upon signin

    Returns:
        refresh status and provider
    """
    if not REQUIRE_AUTH:
        response = JSONResponse(
            {
                "id_token": "anonymous",
                "access_token": "",
                "refresh_token": "",
            }
        )
        _set_auth_cookies(response, "anonymous", "")
        return response
    refresh_token = request.cookies.get(REFRESH_COOKIE)
    if not refresh_token:
        raise HTTPException(status_code=401, detail="missing refresh token")
    provider = request.cookies.get(PROVIDER_COOKIE)
    try:
        try:
            auth_result = identity_provider.refresh_session(
                refresh_token, provider=provider
            )
        except TypeError:
            auth_result = identity_provider.refresh_session(refresh_token)
        user_info = auth_result.user_info
    except IdentityProviderError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    email = _resolve_user_email(user_info)
    user = data_manager.getUser(email) if email else None
    if user is None:
        _log.info(f"user {email} is not found in database")
        data_manager.recordHistory("refresh", email or "unknown", notes="denied access")
        raise HTTPException(
            status_code=403,
            detail=_build_auth_failure(
                "account_not_registered",
                "This account is not registered for this application. Please login with a different account or contact the development team to gain access.",
            ),
        )
    authorized = util.validateUser(user)
    if not authorized:
        _log.info("user is not authorized")
        data_manager.recordHistory("refresh", email, notes="denied access")
        raise HTTPException(
            status_code=403,
            detail=_build_auth_failure(
                "account_not_authorized",
                "Your account does not currently have a valid role assignment.",
            ),
        )
    data_manager.recordHistory("refresh", email)
    response = JSONResponse({"status": "ok", "provider": auth_result.provider})
    _set_auth_cookies(
        response,
        auth_result.id_token,
        auth_result.refresh_token,
        provider=auth_result.provider,
    )
    return response


@router.post("/check_auth")
def check_authorization(request: Request, user_info: dict = Depends(authenticate)):
    """Ensure user is authorized.

    Args:
        id_token: token provided upon signin

    Returns:
        user account information
    """
    email = user_info["email"]
    db = os.environ.get("DB_CONNECTION", None)
    if db and "staging" in db:
        environment = "staging"
    else:
        environment = os.environ.get("ENVIRONMENT", None)
    if not REQUIRE_AUTH:
        user = user_info
    else:
        user = data_manager.getUser(email)
        if user is None:
            raise HTTPException(
                status_code=403,
                detail=_build_auth_failure(
                    "account_not_registered",
                    "This account is not registered for this application. Please login with a different account or contact the development team to gain access.",
                ),
            )
    response = JSONResponse({"user_data": user, "environment": environment})
    _set_csrf_cookie(response, request.cookies.get(CSRF_COOKIE))
    return response


@router.post("/logout")
def logout(request: Request):
    """Log user out, revoke refresh token.

    Args:
        refresh_token: refresh token provided upon signin

    Returns:
        response code
    """
    refresh_token = request.cookies.get(REFRESH_COOKIE)
    provider = request.cookies.get(PROVIDER_COOKIE)
    logout_status = 200
    if refresh_token:
        if hasattr(identity_provider, "revoke_token"):
            logout_status = identity_provider.revoke_token(
                refresh_token, provider=provider
            )
        else:
            response = requests.post(
                "https://oauth2.googleapis.com/revoke",
                params={"token": refresh_token},
                headers={"content-type": "application/x-www-form-urlencoded"},
                timeout=10,
            )
            logout_status = response.status_code
    json_response = JSONResponse({"logout_status": logout_status})
    _clear_auth_cookies(json_response, request)
    return json_response


@router.get("/get_projects", response_model=list)
def get_projects(user_info: dict = Depends(authenticate)):
    """Fetch all projects that a user has access to.

    Returns:
        List containing projects and metadata
    """
    # resp = data_manager.fetchProjects(user_info.get("email", ""))
    resp = data_manager.fetchProjects(user_info)
    return resp


@router.get("/get_record_groups/{project_id}", response_model=dict)
def get_record_groups(project_id: str, user_info: dict = Depends(authenticate)):
    """Fetch all record groups are in a project.

    Returns:
        List containing record groups and metadata
    """
    resp = data_manager.fetchRecordGroups(project_id, user_info)
    return resp


@router.post("/get_records/{get_by}", response_model=dict)
async def get_records(
    request: Request,
    get_by: str,
    page: int = None,
    records_per_page: int = None,
    user_info: dict = Depends(authenticate),
):
    """Fetch records for a given query.

    Args:
        request.query: DB Query

    Returns:
        List of records
    """
    data = await request.json()
    if get_by == "project" or get_by == "record_group":
        sort_by = data.get(
            "sort", ["dateCreated", 1]
        )  ## 1 is ascending, -1 is descending`
        if sort_by[1] != 1 and sort_by[1] != -1:
            sort_by[1] = 1
        filter_by = data.get("filter", {})
        if get_by == "project":
            project_id = data.get("id", None)
            if project_id is not None:
                records, record_count = data_manager.fetchRecordsByProject(
                    user_info,
                    project_id,
                    page,
                    records_per_page,
                    sort_by,
                    filter_by,
                )
                return {"records": records, "record_count": record_count}
        elif get_by == "record_group":
            rg_id = data.get("id", None)
            if rg_id is not None:
                if not REQUIRE_AUTH:
                    user_info = _get_anonymous_user_from_request(request)
                if rg_id not in data_manager.getUserRecordGroups(user_info):
                    raise HTTPException(
                        403, detail="You are not authorized to view these records"
                    )
                # Read activity first so a completion during the records query
                # causes one final refresh rather than leaving stale rows visible.
                has_active_processing_jobs = data_manager.hasActiveProcessingJobs(rg_id)
                records, record_count = data_manager.fetchRecordsByRecordGroup(
                    user_info, rg_id, page, records_per_page, sort_by, filter_by
                )
                return {
                    "records": records,
                    "record_count": record_count,
                    "has_active_processing_jobs": has_active_processing_jobs,
                }
    elif get_by == "team":
        sort_by = data.get(
            "sort", ["dateCreated", 1]
        )  ## 1 is ascending, -1 is descending`
        if sort_by[1] != 1 and sort_by[1] != -1:
            sort_by[1] = 1
        filter_by = data.get("filter", {})
        records, record_count = data_manager.fetchRecordsByTeam(
            user_info,
            page,
            records_per_page,
            sort_by,
            filter_by,
        )
        return {"records": records, "record_count": record_count}

    _log.error(f"unable to process record query")
    raise HTTPException(400, detail=f"unable to process record query")


@router.get("/get_processors", response_model=dict)
def get_processors(user_info: dict = Depends(authenticate)):
    """Fetch all processors for a given state/organization.

    Returns:
        List containing processors and metadata
    """
    resp = data_manager.fetchProcessors(user_info)
    return resp


@router.get("/get_record_group/{rg_id}")
def get_record_group_data(
    rg_id: str,
    user_info: dict = Depends(authenticate),
):
    """Fetch record group data.

    Args:
        rg_id: Document group identifier

    Returns:
        Dictionary containing record group data, list of records
    """
    project_document, rg_data = data_manager.fetchRecordGroupData(rg_id, user_info)
    if rg_data is None:
        raise HTTPException(
            403,
            detail=f"You do not have access to this project, please contact the project creator to gain access.",
        )
    return {
        "rg_data": rg_data,
        "project": project_document,
    }


@router.post("/get_record/{record_id}")
async def get_record_data(
    request: Request,
    record_id: str,
    background_tasks: BackgroundTasks,
    user_info: dict = Depends(authenticate),
):
    """Fetch document record data.

    Args:
        record_id: Record identifier

    Returns:
        List containing record data
    """
    try:
        data = await request.json()
        location = data.get("location")
        group_id = data.get("group_id")
        filterBy = data.get("filterBy")
        sortBy = data.get("sortBy")
        if location and group_id:
            page_state = {
                "location": location,
                "group_id": group_id,
                "filterBy": filterBy,
                "sortBy": sortBy,
            }
        else:
            page_state = None
    except Exception as e:
        _log.info(f"unable to get page state: {e}")
        page_state = None
    record, is_locked = schema_operation(
        data_manager.fetchRecordData,
        record_id,
        user_info,
        page_state=page_state,
        background_tasks=background_tasks,
    )
    if record is None:
        raise HTTPException(
            403,
            detail=f"You do not have access to this record, please contact the project creator to gain access.",
        )

    ## get record schema, if this record group has one
    processor_attributes = data_manager.getRecordGroupSchemaMap(
        record["rg_id"], user=user_info
    )

    ## lock record if it is awaiting verification and user does not have permission to verify
    verification_status = record.get("verification_status", None)
    if (
        verification_status == "required" or verification_status == "verified"
    ) and not is_locked:
        if not data_manager.hasPermission(user_info["email"], "verify_record"):
            if verification_status == "required":
                lockedMessage = "This record is awaiting verification by a team lead."
            else:
                lockedMessage = f"This record has been verified as {record.get('review_status')}, and can only be edited by a team lead."
            return JSONResponse(
                status_code=303,
                content={
                    "direction": "next",
                    "recordData": record,
                    "lockedMessage": lockedMessage,
                    "recordSchema": processor_attributes,
                },
            )
    if is_locked:
        return JSONResponse(
            status_code=303,
            content={
                "direction": "next",
                "recordData": record,
                "lockedMessage": "This record is currently being reviewed by a team member.",
                "recordSchema": processor_attributes,
            },
        )
    return {"recordData": record, "recordSchema": processor_attributes}


@router.get("/get_record_notes/{record_id}")
def get_record_notes(record_id: str, user_info: dict = Depends(authenticate)):
    """Fetch record notes.

    Args:
        record_id: Record identifier

    Returns:
        List containing record notes
    """
    record_notes = data_manager.fetchRecordNotes(record_id, user_info)

    return record_notes


@router.get("/get_record_history/{record_id}")
def get_record_history(record_id: str, user_info: dict = Depends(authenticate)):
    """Fetch record history.

    Args:
        record_id: Record identifier

    Returns:
        List containing record history
    """
    record_history = data_manager.fetchRecordHistory(record_id, user_info)
    if record_history is None:
        raise HTTPException(
            403,
            detail=f"You do not have access to this record, please contact the project creator to gain access.",
        )
    return record_history


@router.get("/get_processor_data/{google_id}", response_model=dict)
def get_processor_data(google_id: str, user_info: dict = Depends(authenticate)):
    """Fetch processor data for provided id.

    Returns:
        Dictionary containing processor data
    """
    resp = data_manager.getProcessorById(google_id, user_info)
    return resp


@router.get("/get_column_data/{location}/{_id}", response_model=Optional[dict])
def get_column_data(
    location: str,
    _id: str,
    selected_record_groups: list[str] = Query(None),
    user_info: dict = Depends(authenticate),
):
    """Fetch processor data for provided id.

    Returns:
        Dictionary containing processor data
    """
    resp = data_manager.fetchColumnData(
        location, _id, user=user_info, selected_record_groups=selected_record_groups
    )
    return resp


@router.get("/get_team_info")
def get_team_info(user_info: dict = Depends(authenticate)):
    """Get user's team information

    Returns:
        Dictionary containing team information
    """
    resp = data_manager.fetchTeamInfo(user_info["email"], user_info.get("default_team"))
    return resp


@router.post("/add_project")
async def add_project(request: Request, user_info: dict = Depends(authenticate)):
    """Add new project.

    Args:
        Request body
            data: Project data

    Returns:
        New project id
    """
    if not data_manager.hasPermission(user_info["email"], "create_project"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to create projects for this team. Please contact a team lead.",
        )
    data = await request.json()
    new_id = data_manager.createProject(data, user_info)
    return new_id


@router.post("/add_record_group")
async def add_record_group(request: Request, user_info: dict = Depends(authenticate)):
    """Add new record group.

    Args:
        Request body
            data: Document group data

    Returns:
        New project id
    """
    if not data_manager.hasPermission(user_info["email"], "create_record_group"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to create record groups for this team. Please contact a team lead.",
        )
    data = await schema_request_body(request)
    new_id = schema_operation(data_manager.createRecordGroup, data, user_info)
    return new_id


@router.post("/import_json_record_group/{project_id}")
async def import_json_record_group(
    project_id: str, request: Request, user_info: dict = Depends(authenticate)
):
    """Create a processorless record group and import records from JSON."""
    if not data_manager.hasPermission(user_info["email"], "create_record_group"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to create record groups for this team. Please contact a team lead.",
        )
    if not data_manager.hasPermission(user_info["email"], "upload_document"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to upload records for this project. Please contact a team lead or project manager.",
        )

    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, detail="JSON import request body is required.")

    try:
        return schema_operation(
            data_manager.createRecordGroupFromJsonImport, project_id, data, user_info
        )
    except PermissionError:
        raise HTTPException(
            403,
            detail=f"You do not have access to this project, please contact the project creator to gain access.",
        )
    except ValueError as e:
        raise HTTPException(400, detail=str(e))


@router.post("/import_json_records/{rg_id}")
async def import_json_records(
    rg_id: str, request: Request, user_info: dict = Depends(authenticate)
):
    """Append records to an existing record group from JSON."""
    if not data_manager.hasPermission(user_info["email"], "upload_document"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to upload records for this project. Please contact a team lead or project manager.",
        )

    _, rg_data = data_manager.fetchRecordGroupData(rg_id, user_info)
    if rg_data is None:
        raise HTTPException(
            403,
            detail=f"You do not have access to this record group, please contact the project creator to gain access.",
        )

    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, detail="JSON import request body is required.")

    prevent_duplicates = True
    if isinstance(data, dict):
        prevent_duplicates = data.get(
            "preventDuplicates", data.get("prevent_duplicates", True)
        )
    try:
        return schema_operation(
            data_manager.importJsonRecords,
            rg_id,
            data,
            user_info,
            prevent_duplicates=prevent_duplicates,
        )
    except ValueError as e:
        raise HTTPException(400, detail=str(e))


@router.post("/import_record_file_record_group/{project_id}")
async def import_record_file_record_group(
    project_id: str,
    file: UploadFile = File(...),
    record_group_name: str = Form(...),
    record_group_description: str = Form(""),
    document_type: str = Form("JSON Import"),
    preventDuplicates: bool = Form(True),
    user_info: dict = Depends(authenticate),
):
    """Create a processorless record group from an uploaded JSON or CSV export."""
    if not data_manager.hasPermission(user_info["email"], "create_record_group"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to create record groups for this team. Please contact a team lead.",
        )
    if not data_manager.hasPermission(user_info["email"], "upload_document"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to upload records for this project. Please contact a team lead or project manager.",
        )

    try:
        import_package = data_manager.parseImportFile(file.filename, await file.read())
        return schema_operation(
            data_manager.createRecordGroupFromJsonImport,
            project_id,
            {
                "record_group": {
                    "name": record_group_name,
                    "description": record_group_description,
                    "documentType": document_type,
                },
                "import_package": import_package,
                "preventDuplicates": preventDuplicates,
            },
            user_info,
        )
    except PermissionError:
        raise HTTPException(
            403,
            detail=f"You do not have access to this project, please contact the project creator to gain access.",
        )
    except ValueError as e:
        raise HTTPException(400, detail=str(e))


@router.post("/import_record_file_records/{rg_id}")
async def import_record_file_records(
    rg_id: str,
    file: UploadFile = File(...),
    preventDuplicates: bool = Form(True),
    user_info: dict = Depends(authenticate),
):
    """Append records to an existing record group from an uploaded JSON or CSV file."""
    if not data_manager.hasPermission(user_info["email"], "upload_document"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to upload records for this project. Please contact a team lead or project manager.",
        )

    _, rg_data = data_manager.fetchRecordGroupData(rg_id, user_info)
    if rg_data is None:
        raise HTTPException(
            403,
            detail=f"You do not have access to this record group, please contact the project creator to gain access.",
        )

    try:
        import_package = data_manager.parseImportFile(file.filename, await file.read())
        return schema_operation(
            data_manager.importJsonRecords,
            rg_id,
            {"import_package": import_package},
            user_info,
            prevent_duplicates=preventDuplicates,
        )
    except ValueError as e:
        raise HTTPException(400, detail=str(e))


@router.post("/preview_record_file_record_group/{project_id}")
async def preview_record_file_record_group(
    project_id: str,
    file: UploadFile = File(...),
    preventDuplicates: bool = Form(True),
    user_info: dict = Depends(authenticate),
):
    """Preview import counts for a new processorless record group."""
    if not data_manager.hasPermission(user_info["email"], "create_record_group"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to create record groups for this team. Please contact a team lead.",
        )
    if not data_manager.hasPermission(user_info["email"], "upload_document"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to upload records for this project. Please contact a team lead or project manager.",
        )
    if not data_manager.userCanAccessProject(project_id, user_info):
        raise HTTPException(
            403,
            detail=f"You do not have access to this project, please contact the project creator to gain access.",
        )

    try:
        import_package = data_manager.parseImportFile(file.filename, await file.read())
        return data_manager.previewJsonRecords(
            None,
            {"import_package": import_package},
            prevent_duplicates=preventDuplicates,
        )
    except ValueError as e:
        raise HTTPException(400, detail=str(e))


@router.post("/preview_record_file_records/{rg_id}")
async def preview_record_file_records(
    rg_id: str,
    file: UploadFile = File(...),
    preventDuplicates: bool = Form(True),
    user_info: dict = Depends(authenticate),
):
    """Preview import counts for appending JSON or CSV records."""
    if not data_manager.hasPermission(user_info["email"], "upload_document"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to upload records for this project. Please contact a team lead or project manager.",
        )

    _, rg_data = data_manager.fetchRecordGroupData(rg_id, user_info)
    if rg_data is None:
        raise HTTPException(
            403,
            detail=f"You do not have access to this record group, please contact the project creator to gain access.",
        )

    try:
        import_package = data_manager.parseImportFile(file.filename, await file.read())
        return data_manager.previewJsonRecords(
            rg_id,
            {"import_package": import_package},
            prevent_duplicates=preventDuplicates,
        )
    except ValueError as e:
        raise HTTPException(400, detail=str(e))


@router.post("/connect_record_group_processor/{rg_id}")
async def connect_record_group_processor(
    rg_id: str, request: Request, user_info: dict = Depends(authenticate)
):
    data = await schema_request_body(request)
    return await run_in_threadpool(
        schema_operation,
        data_manager.connectRecordGroupProcessor,
        rg_id,
        data.get("processorId") or data.get("processor_id"),
        user_info,
        schema_id=data.get("schema_id"),
    )


@router.post("/upload_record_images/{record_id}")
async def upload_record_images(
    record_id: str,
    files: list[UploadFile] = File(...),
    user_info: dict = Depends(authenticate),
):
    """Attach display image files to an existing record."""
    if not data_manager.hasPermission(user_info["email"], "upload_document"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to upload records for this project. Please contact a team lead or project manager.",
        )

    record = data_manager.fetchRecordForUser(record_id, user_info)
    if record is None:
        raise HTTPException(
            403,
            detail=f"You do not have access to this record, please contact the project creator to gain access.",
        )
    if not files:
        raise HTTPException(400, detail="At least one image file is required.")

    allowed_extensions = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".pdf"}
    output_paths = []
    files_to_delete = []
    try:
        for idx, file in enumerate(files):
            original_name = os.path.basename(file.filename or f"image-{idx + 1}.png")
            base_name, file_ext = os.path.splitext(original_name)
            file_ext = file_ext.lower()
            if file_ext not in allowed_extensions:
                raise HTTPException(
                    400,
                    detail=f"{original_name} is not a supported image or PDF file.",
                )

            unique_base_name = f"{base_name or 'image'}-{secrets.token_hex(4)}"
            original_output_path = (
                f"{data_manager.app_settings.img_dir}/{unique_base_name}{file_ext}"
            )
            async with aiofiles.open(original_output_path, "wb") as out_file:
                chunk_size = 1024 * 1024
                while True:
                    chunk = await file.read(chunk_size)
                    if not chunk:
                        break
                    await out_file.write(chunk)
            files_to_delete.append(original_output_path)

            if file_ext in (".tif", ".tiff"):
                converted_paths = convert_tiff(
                    unique_base_name, file_ext, data_manager.app_settings.img_dir
                )
                output_paths.extend(converted_paths)
                files_to_delete.extend(converted_paths)
            elif file_ext == ".pdf":
                converted_paths = convert_pdf(
                    unique_base_name, file_ext, data_manager.app_settings.img_dir
                )
                output_paths.extend(converted_paths)
                files_to_delete.extend(converted_paths)
            else:
                output_paths.append(original_output_path)

        image_file_names = [
            os.path.basename(output_path) for output_path in output_paths
        ]
        await storage_api.upload_files(
            file_paths=output_paths,
            file_names=image_file_names,
            folder=storage_api.get_record_image_directory(
                record.get("record_group_id"), record_id
            ),
        )
        return data_manager.appendRecordImages(record_id, image_file_names, user_info)
    finally:
        for file_path in set(files_to_delete):
            try:
                if os.path.isfile(file_path):
                    os.remove(file_path)
            except OSError as e:
                _log.info(f"unable to delete temporary image file {file_path}: {e}")


@router.post("/upload_document/{rg_id}/{user_email}")
async def upload_document(
    rg_id: str,
    user_email: str,
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    reprocessed: bool = False,
    preventDuplicates: bool = False,
    run_cleaning_functions: bool = True,
    undeployProcessor: bool = True,
):
    """Upload document for processing. Documents are processed asynchronously.

    Args:
        rg_id: Record group identifier to be associated with this document
        file: Document file

    Returns:
        New document record identifier.
    """
    user_email = user_email.lower()
    if not REQUIRE_AUTH:
        user_info = _get_anonymous_user_from_request(request)
    elif not data_manager.hasPermission(user_email, "upload_document"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to upload records for this project. Please contact a team lead or project manager.",
        )
    else:
        user_info = data_manager.getUserInfo(user_email)
        if user_info is None:
            raise HTTPException(404, detail=f"User not found")

    if preventDuplicates:
        record_exists = data_manager.checkIfRecordExists(file.filename, rg_id)
        if record_exists:
            return JSONResponse(
                status_code=208,
                content={"message": f"{file.filename} exists for {rg_id}, returning"},
            )

    project_is_valid = data_manager.checkRecordGroupValidity(rg_id)
    if not project_is_valid:
        raise HTTPException(404, detail=f"Project not found")
    schema_operation(data_manager.getRecordGroupProcessingConfig, rg_id, user_info)
    filename, file_ext = os.path.splitext(file.filename)

    if file_ext.lower() == ".zip":
        backend_url = str(request.base_url)
        output_dir = f"{data_manager.app_settings.img_dir}"
        return process_zip(
            rg_id, user_info, background_tasks, file, output_dir, filename, backend_url
        )

    else:
        original_output_path = f"{data_manager.app_settings.img_dir}/{file.filename}"
        mime_type = file.content_type
        ## read document file
        try:
            async with aiofiles.open(original_output_path, "wb") as out_file:
                chunk_size = 1024 * 1024
                while True:
                    chunk = await file.read(chunk_size)
                    if not chunk:
                        break
                    await out_file.write(chunk)
            return process_document(
                rg_id,
                user_info,
                background_tasks,
                original_output_path,
                file_ext,
                filename,
                data_manager,
                mime_type,
                doc_ai_input_path=original_output_path,
                reprocessed=reprocessed,
                run_cleaning_functions=run_cleaning_functions,
                undeployProcessor=undeployProcessor,
            )
        except Exception as e:
            _log.error(f"unable to read image file: {e}")
            raise HTTPException(400, detail=f"Unable to process image file: {e}")


@router.post("/upload_splitter_documents")
async def upload_splitter_documents(
    background_tasks: BackgroundTasks,
    files: list[UploadFile] = File(...),
    processor_id: Optional[str] = Form(None),
    processor_name: Optional[str] = Form(None),
    bucket_name: Optional[str] = Form(None),
    group_name: Optional[str] = Form(None),
    user_info: dict = Depends(authenticate),
):
    """Upload PDF document(s) into GCS at <SPLITTER_BUCKET_NAME>/Original Documents/<SPLITTER_GROUP_NAME>
    and run GoogleDocumentProcessor strictly on the uploaded file(s).
    """
    user_email = (user_info.get("email") or "").lower()
    if REQUIRE_AUTH and not data_manager.hasPermission(user_email, "upload_document"):
        raise HTTPException(
            403,
            detail="You are not authorized to upload records. Please contact a team lead or project manager.",
        )

    collaborator = data_manager.getCollaboratorForUser(user_info)
    if collaborator != "rrc":
        raise HTTPException(
            403,
            detail="Splitter document upload is only available when the collaborator is RRC.",
        )

    splitter_processor = None
    if processor_id:
        splitter_processor = data_manager.getSplitterById(processor_id, user_info)
    if splitter_processor is None and processor_name:
        splitter_processor = data_manager.getSplitterByName(processor_name, user_info)
    if splitter_processor is None:
        splitter_list = data_manager.createSplittersList(user_info)
        if len(splitter_list) == 1:
            splitter_processor = splitter_list[0]
    if splitter_processor is None:
        raise HTTPException(
            400,
            detail="A valid splitter processor is required.",
        )

    if not files:
        raise HTTPException(400, detail="At least one PDF file is required.")

    file_names = []
    file_bytes_list = []
    for upload_file in files:
        raw_name = os.path.basename((upload_file.filename or "").strip())
        if not raw_name:
            continue
        _, ext = os.path.splitext(raw_name)
        if ext.lower() != ".pdf":
            raise HTTPException(
                400,
                detail=f"Only PDF files are supported for splitter processing (got '{raw_name}').",
            )
        content = await upload_file.read()
        if not content:
            raise HTTPException(400, detail=f"Uploaded file '{raw_name}' is empty.")
        file_names.append(raw_name)
        file_bytes_list.append(content)

    if not file_names:
        raise HTTPException(400, detail="At least one valid PDF file is required.")

    try:
        resolved_bucket = batch_document_processing.resolve_splitter_bucket(bucket_name)
        resolved_group = batch_document_processing.resolve_splitter_group(group_name)
    except ValueError as e:
        raise HTTPException(400, detail=str(e))

    target_folder = (
        f"Original Documents/{resolved_group}" if resolved_group else "Original Documents"
    )
    from ogrre.internal.document_ai_client import _resolve_document_ai_service_account_path

    splitter_service_file = _resolve_document_ai_service_account_path()
    try:
        uploaded_urls = await storage_api.upload_splitter_files(
            file_bytes_list=file_bytes_list,
            file_names=file_names,
            bucket_name=resolved_bucket,
            folder=target_folder,
            service_file=splitter_service_file,
        )
    except ValueError as e:
        raise HTTPException(400, detail=str(e))
    except Exception as e:
        _log.error(f"unable to upload splitter documents to GCS: {e}")
        raise HTTPException(500, detail=f"Failed to upload splitter documents to GCS: {e}")

    job_id = secrets.token_hex(12)
    resolved_processor_name = (
        splitter_processor.get("Processor Name") or splitter_processor.get("name")
    )
    resolved_processor_id = (
        splitter_processor.get("Processor ID") or splitter_processor.get("processorId")
    )
    resolved_processor_version_id = (
        splitter_processor.get("Model ID") or splitter_processor.get("modelId")
    )
    resolved_processor_labels = splitter_processor.get("processor_labels") or []
    data_manager.createSplitterJob(
        job_id=job_id,
        user_info=user_info,
        processor_name=resolved_processor_name,
        processor_id=resolved_processor_id,
        processor_version_id=resolved_processor_version_id,
        processor_labels=resolved_processor_labels,
        bucket_name=resolved_bucket,
        group_name=resolved_group,
        uploaded_files=file_names,
    )

    try:
        job = await run_in_threadpool(
            dispatch_splitter_job,
            job_id,
            data_manager,
            background_tasks=background_tasks,
        )
    except Exception as error:
        _log.exception("unable to dispatch splitter job %s", job_id)
        raise HTTPException(
            500, detail=f"Unable to start splitter job: {error}"
        )

    return {
        "job_id": job_id,
        "status": (job or {}).get("status", "queued"),
        "bucket_name": resolved_bucket,
        "folder": target_folder,
        "processor_name": resolved_processor_name,
        "processor_id": resolved_processor_id,
        "processor_version_id": resolved_processor_version_id,
        "uploaded_files": file_names,
        "uploaded_uris": uploaded_urls,
    }


def _require_splitter_job(job_id: str, user_info: dict):
    job = data_manager.getSplitterJob(job_id)
    if job is None:
        raise HTTPException(404, detail="Splitter job not found.")
    if REQUIRE_AUTH:
        user_email = (user_info.get("email") or "").lower()
        job_owner = (job.get("user_email") or "").lower()
        user_team = user_info.get("default_team")
        job_team = job.get("team")
        same_owner = bool(user_email and user_email == job_owner)
        same_team = bool(user_team and job_team and user_team == job_team)
        if not same_owner and not same_team:
            raise HTTPException(
                403,
                detail="You are not authorized to access this splitter job.",
            )
    return job


@router.get("/splitter_jobs/{job_id}")
def get_splitter_job(
    job_id: str,
    user_info: dict = Depends(authenticate),
):
    """Fetch status and split summary metadata for a splitter job."""
    return _require_splitter_job(job_id, user_info)


@router.get("/splitter_jobs/{job_id}/download")
def get_splitter_job_download(
    job_id: str,
    request: Request,
    user_info: dict = Depends(authenticate),
):
    """Return a signed download URL for a completed splitter job's ZIP archive."""
    job = _require_splitter_job(job_id, user_info)
    status = job.get("status")
    if status != "completed":
        raise HTTPException(
            409,
            detail=f"Splitter job is not ready for download (current status: {status}).",
        )
    storage_key = job.get("zip_storage_key")
    filename = job.get("zip_filename") or f"{job_id}.zip"
    expires_at = job.get("expires_at")
    if not storage_key:
        raise HTTPException(404, detail="Splitter ZIP archive is not available.")
    if expires_at is not None and time.time() >= expires_at:
        raise HTTPException(410, detail="Splitter ZIP archive has expired.")

    backend_url = str(request.base_url).rstrip("/")
    download_url = storage_api.get_export_download_url(
        storage_key,
        filename=filename,
        expires_at=expires_at,
        job_id=job_id,
        backend_url=backend_url,
    )
    if not download_url:
        raise HTTPException(
            500, detail="Unable to generate splitter ZIP download URL."
        )

    return {
        "job_id": job_id,
        "download_url": download_url,
        "filename": filename,
        "expires_at": expires_at,
    }


@router.post("/batch_process_documents/{rg_id}")
async def batch_process_documents(
    rg_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    user_info: dict = Depends(authenticate),
):
    """Process documents from a GCS bucket/prefix with Document AI Batch API.

    Request body:
        {
            "bucketName": "source-bucket-name",
            "prefix": "optional/folder/path/",
            "run_cleaning_functions": true,
            "preventDuplicates": true,
            "outputBucketName": "optional-output-bucket-name",
            "outputPrefix": "optional/output/folder/"
        }

    Notes:
        - bucketName is required. Send only the bucket name, not a gs:// URI.
        - prefix is optional. Omit it or send "" to process the whole bucket.
          When present, send only the folder path inside the bucket.
          Trailing slash is optional; the backend normalizes it to a folder
          boundary so "folder/name" does not also match "folder/name_extra".
          Example: "incoming/well-records/".
        - run_cleaning_functions defaults to true.
        - preventDuplicates defaults to false for API compatibility. When true,
          files with names that already exist in the record group are skipped.
        - outputBucketName/outputPrefix are optional and control where Document AI
          batch JSON output is written. They do not control frontend display PNGs.
        - The backend stores PNG display copies at:
          uploads/{record-group-id}/{record-id}/{png-files}
          and does not delete or modify source files in the request bucket.
    """
    if not REQUIRE_AUTH:
        user_info = _get_anonymous_user_from_request(request)

    user_email = user_info["email"].lower()
    if not data_manager.hasPermission(user_email, "upload_document"):
        raise HTTPException(
            403,
            detail="You are not authorized to upload records for this project. Please contact a team lead or project manager.",
        )

    project_is_valid = data_manager.checkRecordGroupValidity(rg_id)
    if not project_is_valid:
        raise HTTPException(404, detail="Project not found")
    if rg_id not in data_manager.getUserRecordGroups(user_info):
        raise HTTPException(
            403,
            detail="You are not authorized to upload records for this record group.",
        )

    try:
        req = await request.json()
    except ValueError as error:
        raise HTTPException(400, detail="Request body must be valid JSON") from error
    if not isinstance(req, dict):
        raise HTTPException(400, detail="Request body must be a JSON object")
    bucket_name = req.get("bucketName") or req.get("bucket_name") or req.get("bucket")
    prefix = req.get("prefix") or req.get("folderPath") or req.get("folder") or ""
    output_bucket_name = req.get("outputBucketName") or req.get("output_bucket_name")
    output_prefix = req.get("outputPrefix") or req.get("output_prefix")
    run_cleaning_functions = req.get(
        "run_cleaning_functions", req.get("runCleaningFunctions", True)
    )
    prevent_duplicates = req.get(
        "prevent_duplicates", req.get("preventDuplicates", False)
    )

    if not bucket_name:
        raise HTTPException(400, detail="bucketName is required")

    job_id = batch_document_processing.create_batch_document_job(
        data_manager=data_manager,
        rg_id=rg_id,
        user_info=user_info,
        bucket_name=bucket_name,
        prefix=prefix,
        output_bucket_name=output_bucket_name,
        output_prefix=output_prefix,
        run_cleaning_functions=run_cleaning_functions,
        prevent_duplicates=prevent_duplicates,
    )
    try:
        job = await run_in_threadpool(
            dispatch_batch_processing_job,
            job_id,
            data_manager,
            background_tasks=background_tasks,
        )
    except Exception as error:
        _log.exception("unable to dispatch batch processing job %s", job_id)
        raise HTTPException(
            500, detail="Unable to start document processing"
        ) from error
    return {"job_id": job_id, "status": job.get("status", "queued")}


def _require_upload_access(rg_id, request, user_info):
    if not REQUIRE_AUTH:
        user_info = _get_anonymous_user_from_request(request)
    if not data_manager.hasPermission(user_info["email"], "upload_document"):
        raise HTTPException(403, detail="You are not authorized to upload records.")
    if rg_id not in data_manager.getUserRecordGroups(user_info):
        raise HTTPException(
            403,
            detail="You are not authorized to upload records for this record group.",
        )
    return user_info


def _directory_upload_config():
    direct = (
        storage_api.STORAGE_BACKEND == "google"
        and bool(storage_api.BUCKET_NAME)
        and document_ai_api.DOCUMENT_AI_BACKEND == "google"
    )
    # The legacy path is only available in development; a GKE API must not
    # silently take over document processing when storage is misconfigured.
    legacy = os.getenv("PROCESSING_JOB_MODE", "background") == "background"
    return {
        "mode": "direct" if direct else "legacy" if legacy else "unavailable",
        **directory_upload.limits(),
    }


def _require_directory_session(rg_id, session_id, user_info):
    session = data_manager.getDirectoryUpload(session_id, rg_id, user_info)
    if session is None:
        raise HTTPException(404, detail="Directory upload session not found")
    return session


@router.get("/directory_uploads/{rg_id}/config")
def get_directory_upload_config(
    rg_id: str, request: Request, user_info: dict = Depends(authenticate)
):
    _require_upload_access(rg_id, request, user_info)
    return _directory_upload_config()


@router.post("/directory_uploads/{rg_id}/sessions")
async def create_directory_upload(
    rg_id: str, request: Request, user_info: dict = Depends(authenticate)
):
    user_info = _require_upload_access(rg_id, request, user_info)
    if _directory_upload_config()["mode"] != "direct":
        raise HTTPException(
            400,
            detail="Direct directory uploads require Google storage and Document AI.",
        )
    try:
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 2 * 1024 * 1024:
                raise HTTPException(413, detail="Directory manifest is too large")
            body.extend(chunk)
        session = await run_in_threadpool(
            data_manager.createDirectoryUpload, rg_id, user_info, json.loads(body)
        )
        return {
            "session_id": session["_id"],
            "expires_at": session["expires_at"],
            "files": session["files"],
            "job": data_manager.getProcessingJob(session["_id"]),
        }
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from error


@router.post("/directory_uploads/{rg_id}/sessions/{session_id}/files/{file_id}")
def create_directory_file_upload(
    rg_id: str,
    session_id: str,
    file_id: str,
    request: Request,
    user_info: dict = Depends(authenticate),
):
    user_info = _require_upload_access(rg_id, request, user_info)
    session = _require_directory_session(rg_id, session_id, user_info)
    origin = request.headers.get("origin")
    if not origin or origin not in auth.parse_allowed_origins():
        raise HTTPException(403, detail="Upload origin is not allowed")
    try:
        return data_manager.getDirectoryUploadFile(session, file_id, origin)
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from error
    except Exception as error:
        # Storage errors can contain upload credentials; do not echo or log URLs.
        _log.error(
            "unable to authorize directory upload session=%s file=%s",
            session_id,
            file_id,
        )
        raise HTTPException(
            502, detail="Unable to prepare file upload. Try again."
        ) from error


@router.post("/directory_uploads/{rg_id}/sessions/{session_id}/finalize")
def finalize_directory_upload(
    rg_id: str,
    session_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    user_info: dict = Depends(authenticate),
):
    user_info = _require_upload_access(rg_id, request, user_info)
    session = _require_directory_session(rg_id, session_id, user_info)
    try:
        job = data_manager.finalizeDirectoryUpload(session, user_info)
        return dispatch_batch_processing_job(
            job["job_id"], data_manager, background_tasks
        )
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from error


@router.get("/processing_jobs/scopes")
def get_processing_history_scopes(
    request: Request, user_info: dict = Depends(authenticate)
):
    user_info = _require_processing_history_permission(request, user_info)
    return data_manager.getJobScopeProjects(user_info)


@router.post("/processing_jobs/history")
async def get_all_processing_job_history(
    request: Request, user_info: dict = Depends(authenticate)
):
    user_info = _require_processing_history_permission(request, user_info)
    try:
        body = await request.json()
        return await run_in_threadpool(
            data_manager.fetchAllProcessingJobHistory, user_info, body
        )
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from error
    except PermissionError as error:
        raise HTTPException(403, detail=str(error)) from error


@router.get("/processing_jobs/{rg_id}")
def list_processing_jobs(
    rg_id: str, request: Request, user_info: dict = Depends(authenticate)
):
    user_info = _require_processing_history_access(rg_id, request, user_info)
    return data_manager.listProcessingJobs(rg_id)


def _require_processing_history_permission(request, user_info):
    if not REQUIRE_AUTH:
        user_info = _get_anonymous_user_from_request(request)
    if not data_manager.hasPermission(user_info["email"], "upload_document"):
        raise HTTPException(
            403, detail="You are not authorized to view upload history."
        )
    return user_info


def _require_processing_history_access(rg_id, request, user_info):
    user_info = _require_processing_history_permission(request, user_info)
    if rg_id not in data_manager.getUserRecordGroups(user_info):
        raise HTTPException(
            403, detail="You are not authorized to view these processing jobs"
        )
    return user_info


@router.post("/processing_jobs/{rg_id}/history")
async def get_processing_job_history(
    rg_id: str, request: Request, user_info: dict = Depends(authenticate)
):
    _require_processing_history_access(rg_id, request, user_info)
    try:
        body = await request.json()
        return await run_in_threadpool(
            data_manager.fetchProcessingJobHistory, rg_id, body
        )
    except ValueError as error:
        raise HTTPException(400, detail=str(error)) from error


@router.get("/processing_jobs/{rg_id}/{job_id}")
def get_processing_job_details(
    rg_id: str,
    job_id: str,
    request: Request,
    page: int = Query(0, ge=0, le=100000),
    page_size: int = Query(25, ge=1, le=100),
    file_kind: str = Query("records", pattern="^(records|source|failed|skipped)$"),
    user_info: dict = Depends(authenticate),
):
    user_info = _require_processing_history_access(rg_id, request, user_info)
    result = data_manager.fetchProcessingJobDetails(
        rg_id, job_id, file_kind, page, page_size
    )
    if result is None:
        raise HTTPException(404, detail="Processing job not found")
    reason = data_manager.processingJobRetryReason(result["job"], user_info)
    if reason is None:
        try:
            # The summary excludes worker configuration; use it only for this check.
            if not processing_worker_has_stopped(data_manager.getProcessingJob(job_id)):
                reason = "The previous worker is still stopping. Try again shortly."
        except Exception:
            reason = (
                "Unable to confirm the previous worker has stopped. Try again shortly."
            )
    result["retry"] = {"allowed": reason is None, "reason": reason}
    return result


@router.post("/processing_jobs/{rg_id}/{job_id}/retry")
def retry_processing_job(
    rg_id: str,
    job_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    user_info: dict = Depends(authenticate),
):
    user_info = _require_upload_access(rg_id, request, user_info)
    job = data_manager.getProcessingJob(job_id)
    if job is None or job["record_group_id"] != rg_id:
        raise HTTPException(404, detail="Processing job not found")
    session = _require_directory_session(rg_id, job_id, user_info)
    if not processing_worker_has_stopped(job):
        raise HTTPException(
            409, detail="The previous worker is still stopping. Try again shortly."
        )
    if session["expires_at"] <= time.time():
        raise HTTPException(
            400,
            detail="The upload has expired. Contact an administrator to recover failed records.",
        )
    job = data_manager.retryProcessingJob(job_id)
    if job is None:
        raise HTTPException(
            409, detail="This job cannot be retried in its current state"
        )
    return dispatch_batch_processing_job(job_id, data_manager, background_tasks)


@router.post("/batch_process_documents/{rg_id}/check_gcs_path")
async def check_batch_process_documents_gcs_path(
    rg_id: str,
    request: Request,
    user_info: dict = Depends(authenticate),
):
    """Count documents that would be submitted for a GCS batch request.

    Request body matches /batch_process_documents/{rg_id}:
        {
            "bucketName": "source-bucket-name",
            "prefix": "optional/folder/path/",
            "preventDuplicates": true
        }

    The backend applies the same prefix normalization, Document AI Toolbox
    filtering, and duplicate filename detection as the batch processor.
    """
    if not REQUIRE_AUTH:
        user_info = _get_anonymous_user_from_request(request)

    user_email = user_info["email"].lower()
    if not data_manager.hasPermission(user_email, "upload_document"):
        raise HTTPException(
            403,
            detail="You are not authorized to upload records for this project. Please contact a team lead or project manager.",
        )

    project_is_valid = data_manager.checkRecordGroupValidity(rg_id)
    if not project_is_valid:
        raise HTTPException(404, detail="Project not found")
    if rg_id not in data_manager.getUserRecordGroups(user_info):
        raise HTTPException(
            403,
            detail="You are not authorized to upload records for this record group.",
        )

    try:
        req = await request.json()
    except ValueError as error:
        raise HTTPException(400, detail="Request body must be valid JSON") from error
    if not isinstance(req, dict):
        raise HTTPException(400, detail="Request body must be a JSON object")
    bucket_name = req.get("bucketName") or req.get("bucket_name") or req.get("bucket")
    prefix = req.get("prefix") or req.get("folderPath") or req.get("folder") or ""
    prevent_duplicates = req.get(
        "prevent_duplicates", req.get("preventDuplicates", False)
    )

    if not bucket_name:
        raise HTTPException(400, detail="bucketName is required")

    try:
        return batch_document_processing.get_gcs_path_document_summary(
            bucket_name=bucket_name,
            prefix=prefix,
            rg_id=rg_id,
            data_manager=data_manager,
            prevent_duplicates=prevent_duplicates,
        )
    except Exception as e:
        _log.error(f"unable to check GCS bucket/path: {e}")
        raise HTTPException(400, detail=f"Unable to check GCS bucket/path: {e}")


@router.get("/batch_process_documents/{job_id}/status")
async def get_batch_process_documents_status(
    job_id: str,
    request: Request,
    user_info: dict = Depends(authenticate),
):
    """Return status for a batch Document AI processing job."""
    if not REQUIRE_AUTH:
        user_info = _get_anonymous_user_from_request(request)
    if not data_manager.hasPermission(user_info["email"], "upload_document"):
        raise HTTPException(
            403, detail="You are not authorized to view upload history."
        )
    job = data_manager.getProcessingJob(job_id)
    if job is None:
        raise HTTPException(404, detail="Batch document processing job not found")
    if job.get("record_group_id") not in data_manager.getUserRecordGroups(user_info):
        raise HTTPException(
            403, detail="You are not authorized to view this processing job"
        )
    return await run_in_threadpool(reconcile_processing_job, job_id, data_manager)


@router.post("/deploy_processor/{rg_id}")
def deploy_processor(
    rg_id: str,
    background_tasks: BackgroundTasks,
    user_info: dict = Depends(authenticate),
):
    """Deploy processor model.

    Args:
        rg_id: Record group identifier

    Returns:
        Boolean indicating success or not
    """
    user_email = user_info["email"]
    if not data_manager.hasPermission(user_email, "upload_document"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to deploy processors. Please contact a team lead or project manager.",
        )
    try:
        background_tasks.add_task(
            deployProcessor,
            rg_id=rg_id,
            data_manager=data_manager,
            user_info=user_info,
        )
        return 2
    except Exception as e:
        _log.error(f"unable to deploy processor: {e}")
        return 3


@router.post("/undeploy_processor/{rg_id}")
def undeploy_processor(rg_id: str, user_info: dict = Depends(authenticate)):
    """Undeploy processor model.

    Args:
        rg_id: Record group identifier

    Returns:
        Boolean indicating success or not
    """
    user_email = user_info["email"]
    if not data_manager.hasPermission(user_email, "upload_document"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to deploy processors. Please contact a team lead or project manager.",
        )
    try:
        undeployed = undeployProcessor(rg_id, data_manager, user_info=user_info)
        if undeployed:
            return 3
        else:
            return 10
    except Exception as e:
        _log.error(f"unable to undeploy processor: {e}")
        return 10


@router.get("/check_processor_status/{rg_id}")
def check_processor_status(rg_id: str, user_info: dict = Depends(authenticate)):
    """Check status of processor model.

    Args:
        rg_id: Record group identifier

    Returns:
        Boolean indicating deployed or not
    """
    try:
        return check_if_processor_is_deployed(rg_id, data_manager, user_info=user_info)
    except Exception as e:
        _log.error(f"unable to undeploy processor: {e}")
        return 10


@router.post("/update_project/{project_id}")
async def update_project(
    project_id: str, request: Request, user_info: dict = Depends(authenticate)
):
    """Update project data.

    Args:
        project_id: Project identifier
        request body:
            data: New data for provided project

    Returns:
        Success response
    """
    if not data_manager.hasPermission(user_info["email"], "manage_project"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to update projects. Please contact a team lead or project manager.",
        )
    data = await request.json()
    return data_manager.updateProject(project_id, data, user_info)


@router.post("/update_record_group/{rg_id}")
async def update_record_group(
    rg_id: str, request: Request, user_info: dict = Depends(authenticate)
):
    """Update record group data.

    Args:
        rg_id: Project identifier
        request body:
            data: New data for provided project

    Returns:
        Success response
    """
    if not data_manager.hasPermission(user_info["email"], "manage_project"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to update projects. Please contact a team lead or project manager.",
        )
    data = await schema_request_body(request)
    return await run_in_threadpool(
        schema_operation, data_manager.updateRecordGroup, rg_id, data, user_info
    )


@router.post("/update_record/{record_id}")
async def update_record(
    record_id: str, request: Request, user_info: dict = Depends(authenticate)
):
    """Update record data.

    Args:
        record_id: Record identifier
        request body:
            data: New data for provided record

    Returns:
        Success response
    """
    if not data_manager.hasPermission(user_info["email"], "review_record"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to review records. Please contact a team lead or project manager.",
        )
    req = await request.json()
    data = req.get("data", None)
    update_type = req.get("type", None)
    field_to_clean = req.get("fieldToClean", None)
    if update_type == "record_notes":
        update = data_manager.updateRecordNotes(record_id, data, user_info)
    else:
        update = schema_operation(
            data_manager.updateRecord,
            record_id,
            data,
            update_type,
            field_to_clean,
            user_info,
            calling_function="update_record",
            expected_attribute_revision=req.get("attribute_revision"),
        )
    if not update:
        raise HTTPException(status_code=403, detail=f"Record is locked by another user")

    return update


@router.post("/delete_processor/{processor_name}")
def delete_processor(
    processor_name: str, schema_id: str = None, user_info: dict = Depends(authenticate)
):
    return schema_operation(
        data_manager.deleteProcessorSchema,
        processor_name,
        user_info,
        schema_id=schema_id,
    )


@router.post("/delete_project/{project_id}")
def delete_project(
    project_id: str,
    background_tasks: BackgroundTasks,
    user_info: dict = Depends(authenticate),
):
    """Delete project.

    Args:
        project_id: Project identifier

    Returns:
        Success response
    """
    if not data_manager.hasPermission(user_info["email"], "delete"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to delete projects. Please contact a team lead or project manager.",
        )
    data_manager.deleteProject(project_id, background_tasks, user_info)

    return {"response": "success"}


@router.post("/delete_record_group/{rg_id}")
def delete_record_group(
    rg_id: str,
    background_tasks: BackgroundTasks,
    user_info: dict = Depends(authenticate),
):
    """Delete record group.

    Args:
        rg_id: record group identifier

    Returns:
        Success response
    """
    if not data_manager.hasPermission(user_info["email"], "delete"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to delete record groups. Please contact a team lead or project manager.",
        )
    data_manager.deleteRecordGroup(rg_id, background_tasks, user_info)
    return {"response": "success"}


@router.post("/delete_record_group_records/{rg_id}")
async def delete_record_group_records(
    rg_id: str,
    request: Request,
    user_info: dict = Depends(authenticate),
):
    """Delete records in a record group, optionally scoped by current filters.

    Args:
        rg_id: record group identifier
        request.filter: Optional record filter

    Returns:
        Success response
    """
    if not data_manager.hasPermission(user_info["email"], "delete"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to delete records. Please contact a team lead or project manager.",
        )

    try:
        req = await request.json()
    except Exception:
        req = {}

    filter_by = req.get("filter", {})
    if not isinstance(filter_by, dict):
        raise HTTPException(400, detail=f"Filter must be an object.")

    _, rg_data = data_manager.fetchRecordGroupData(rg_id, user_info)
    if rg_data is None:
        raise HTTPException(
            403,
            detail=f"You do not have access to this record group, please contact the project creator to gain access.",
        )

    data_manager.deleteRecordsByRecordGroup(rg_id, filter_by, user_info)
    return {"response": "success"}


@router.post("/delete_record/{record_id}")
def delete_record(record_id: str, user_info: dict = Depends(authenticate)):
    """Delete record.

    Args:
        record_id: Record identifier

    Returns:
        Success response
    """
    if not data_manager.hasPermission(user_info["email"], "delete"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to delete records. Please contact a team lead or project manager.",
        )
    data_manager.deleteRecords([record_id], user_info)

    return {"response": "success"}


@router.post("/delete_records")
async def delete_records(request: Request, user_info: dict = Depends(authenticate)):
    """Delete records.

    Args:
        request.record_ids: List of record identifiers

    Returns:
        Success response
    """
    print(f"inside delete_records")
    if not data_manager.hasPermission(user_info["email"], "delete"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to delete records. Please contact a team lead or project manager.",
        )
    req = await request.json()
    record_ids = req.get("record_ids", [])
    data_manager.deleteRecords(record_ids, user_info)
    return {"response": "success"}


@router.post("/check_if_records_exist/{rg_id}")
async def check_if_records_exist(
    request: Request, rg_id: str, user_info: dict = Depends(authenticate)
):
    """Check if records exist for a given list of files.

    Args:
        file_list: List of file names
        rg_id: record group id

    Returns:
        JSON with duplicate_records
    """
    req = await request.json()
    file_list = req.get("file_list", [])
    return data_manager.checkIfRecordsExist(file_list, rg_id)


def _get_request_origin(request: Request) -> str:
    origin = request.headers.get("origin")
    if origin:
        return origin.rstrip("/")
    referer = request.headers.get("referer")
    if referer:
        parsed = urlsplit(referer)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    allowed_origins = auth.parse_allowed_origins()
    if allowed_origins:
        return allowed_origins[0].rstrip("/")
    return ""


def _require_export_job(
    job_id: str,
    user_info: dict,
    forbidden_detail: str = "You are not authorized to view this export job",
    reconcile: bool = True,
):
    job = (
        reconcile_export_job(job_id, data_manager)
        if reconcile
        else data_manager.getExportJob(job_id)
    )
    if job is None:
        raise HTTPException(status_code=404, detail="Export job not found")
    if not data_manager.canUserAccessExportJob(job, user_info):
        raise HTTPException(status_code=403, detail=forbidden_detail)
    return job


def _require_completed_export_artifact(job_id: str, user_info: dict):
    job = _require_export_job(
        job_id,
        user_info,
        forbidden_detail="You are not authorized to download this export",
        reconcile=True,
    )
    if job.get("status") == "expired":
        raise HTTPException(
            status_code=410,
            detail="This export file has expired (exports are retained for 1 hour).",
        )
    if job.get("status") != "completed":
        raise HTTPException(
            status_code=409,
            detail="This export is not ready for download yet.",
        )

    artifact = job.get("artifact") or {}
    storage_key = artifact.get("storage_key")
    filename = artifact.get("filename") or f"{job.get('output_name') or 'records'}.zip"
    expires_at = job.get("expires_at")
    if expires_at is not None and expires_at <= time.time():
        data_manager.expireExportJobs()
        raise HTTPException(
            status_code=410,
            detail="This export file has expired (exports are retained for 1 hour).",
        )
    if not storage_key:
        raise HTTPException(status_code=404, detail="Export artifact not found")
    return job, storage_key, filename, expires_at


@router.get("/export_jobs/scopes")
def get_export_job_scopes(user_info: dict = Depends(authenticate)):
    """Return projects and record groups available for export history filtering."""
    return data_manager.getJobScopeProjects(user_info)


@router.post("/export_jobs/history")
async def get_export_job_history(
    request: Request,
    user_info: dict = Depends(authenticate),
):
    """Fetch paginated active and historical export jobs for the current user or team."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        return data_manager.fetchExportJobHistory(user_info, body)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/export_jobs/notifications")
def get_export_job_notifications(user_info: dict = Depends(authenticate)):
    """Fetch unread and recent export notifications for the current user."""
    return data_manager.getUserExportNotifications(user_info)


@router.post("/export_jobs/notifications/read")
async def mark_export_job_notifications_read(
    request: Request,
    user_info: dict = Depends(authenticate),
):
    """Mark one or all export job notifications as read for the current user."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object")
    job_id = body.get("job_id")
    mark_all = bool(body.get("mark_all", job_id is None))
    return data_manager.markExportNotificationsRead(
        user_info, job_id=job_id, mark_all=mark_all
    )


@router.get("/export_jobs/{job_id}")
def get_export_job(
    job_id: str,
    user_info: dict = Depends(authenticate),
):
    """Fetch status and metadata for a single export job."""
    return _require_export_job(job_id, user_info)


@router.get("/export_jobs/{job_id}/download")
def get_export_job_download(
    job_id: str,
    request: Request,
    user_info: dict = Depends(authenticate),
):
    """Return a signed download URL (or local storage download URL) for a completed export job."""
    job, storage_key, filename, expires_at = _require_completed_export_artifact(
        job_id, user_info
    )
    backend_url = str(request.base_url).rstrip("/")
    download_url = storage_api.get_export_download_url(
        storage_key,
        filename=filename,
        expires_at=expires_at,
        job_id=job_id,
        backend_url=backend_url,
    )
    if not download_url:
        raise HTTPException(
            status_code=500, detail="Unable to generate export download URL"
        )

    if job.get("request_user", {}).get("email") == user_info.get("email"):
        data_manager.markExportNotificationsRead(
            user_info, job_id=job_id, mark_all=False
        )
    data_manager.recordHistory(
        "downloadRecords",
        user_info.get("email"),
        project_id=job.get("project_id"),
        rg_id=job.get("record_group_id"),
        notes={"job_id": job_id, "filename": filename},
    )
    return {
        "job_id": job_id,
        "download_url": download_url,
        "filename": filename,
        "expires_at": expires_at,
    }


@router.get("/export_jobs/{job_id}/download/file")
def download_local_export_job_file(
    job_id: str,
    user_info: dict = Depends(authenticate),
):
    """Serve the local export ZIP archive directly when running with STORAGE_BACKEND=local."""
    _, storage_key, filename, _ = _require_completed_export_artifact(job_id, user_info)
    local_path = storage_api.get_local_export_file_path(storage_key)
    if not local_path or not os.path.isfile(local_path):
        raise HTTPException(status_code=404, detail="Export file not found on disk")
    return FileResponse(
        local_path,
        media_type="application/zip",
        filename=filename,
    )


@router.post("/export_jobs/{job_id}/rerun")
def rerun_export_job(
    job_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    user_info: dict = Depends(authenticate),
):
    """Create and dispatch a new export job using the configuration of a previous export job."""
    existing = _require_export_job(
        job_id,
        user_info,
        forbidden_detail="You are not authorized to rerun this export",
        reconcile=False,
    )
    try:
        job = data_manager.createExportJob(
            location=existing.get("location") or "record_group",
            target_id=existing.get("target_id") or "",
            user_info=user_info,
            options=existing.get("options") or {},
            output_name=existing.get("output_name"),
            request_origin=_get_request_origin(request),
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        job = dispatch_export_job(
            job["job_id"], data_manager, background_tasks=background_tasks
        )
    except Exception:
        _log.exception(
            "Failed to dispatch rerun export job %s immediately", job["job_id"]
        )
    return job


@router.post("/export_jobs/{job_id}/cancel")
def cancel_export_job(
    job_id: str,
    user_info: dict = Depends(authenticate),
):
    """Cancel an active export job."""
    existing = _require_export_job(
        job_id,
        user_info,
        forbidden_detail="You are not authorized to cancel this export",
        reconcile=False,
    )
    if existing.get("status") not in ("queued", "dispatched", "running"):
        return existing
    return data_manager.completeExportJob(
        job_id,
        "error",
        error="Canceled by user",
    )


@router.get("/api_keys")
def list_api_keys(
    user_info: dict = Depends(authenticate),
):
    """List active API keys for the authenticated user."""
    try:
        return {"api_keys": data_manager.listApiKeys(user_info)}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api_keys")
async def create_api_key(
    request: Request,
    user_info: dict = Depends(authenticate),
):
    """Create a new API key for the authenticated user."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Expected a JSON object")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object")
    try:
        return data_manager.createApiKey(
            user_info,
            name=body.get("name"),
            expires_in_days=body.get("expires_in_days", 90),
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api_keys/{key_id}/revoke")
def revoke_api_key(
    key_id: str,
    user_info: dict = Depends(authenticate),
):
    """Revoke an active API key owned by the authenticated user."""
    try:
        return data_manager.revokeApiKey(user_info, key_id)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/reviewed_records")
def get_reviewed_records(
    request: Request,
    since: Optional[str] = Query(default=None),
    until: Optional[str] = Query(default=None),
    project_id: Optional[str] = Query(default=None),
    record_group_id: Optional[str] = Query(default=None),
    document_type: Optional[str] = Query(default=None),
    page: int = Query(default=0),
    page_size: int = Query(default=100),
    export_format: str = Query(default="json", alias="format"),
    user_info: dict = Depends(authenticate),
):
    """Fetch paginated reviewed records updated since the given or last-recorded timestamp."""
    try:
        result = data_manager.fetchReviewedRecordsExport(
            user_info=user_info,
            since=since,
            until=until,
            project_id=project_id,
            record_group_id=record_group_id,
            document_type=document_type,
            page=page,
            page_size=page_size,
            export_format=export_format,
            request_origin=_get_request_origin(request),
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if "csv" in result:
        headers = {
            "X-Export-Since": str(result["since"]),
            "X-Export-Until": str(result["until"]),
            "X-Total-Count": str(result["total_count"]),
            "X-Page": str(result["page"]),
            "X-Page-Size": str(result["page_size"]),
            "X-Has-More": str(result["has_more"]).lower(),
        }
        if result.get("job_id"):
            headers["X-Export-Job-Id"] = str(result["job_id"])
        return Response(
            content=result["csv"],
            media_type="text/csv",
            headers=headers,
        )
    return result


@router.post("/export_jobs/{location}/{_id}")
async def create_export_job(
    location: str,
    _id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    export_csv: Optional[bool] = None,
    export_json: Optional[bool] = None,
    export_images: Optional[bool] = None,
    export_embedded_pdfs: Optional[bool] = None,
    output_name: Optional[str] = None,
    user_info: dict = Depends(authenticate),
):
    """Create and dispatch an asynchronous export job."""
    try:
        req = await request.json()
    except Exception:
        req = {}
    if not isinstance(req, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object")

    options = dict(req)
    for key, value in (
        ("export_csv", export_csv),
        ("export_json", export_json),
        ("export_images", export_images),
        ("export_embedded_pdfs", export_embedded_pdfs),
    ):
        if value is not None and key not in options:
            options[key] = value

    request_origin = _get_request_origin(request)
    try:
        job = data_manager.createExportJob(
            location,
            _id,
            user_info,
            options,
            output_name=output_name,
            request_origin=request_origin,
        )
        dispatched = dispatch_export_job(
            job["job_id"], data_manager, background_tasks=background_tasks
        )
        return dispatched or job
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        _log.exception("Failed to create export job for %s %s", location, _id)
        raise HTTPException(status_code=500, detail=f"Server error: {e}")


@router.get("/get_users")
def get_users(user_info: dict = Depends(authenticate)):
    """Fetch all users from DB for a given user's team.

    Returns:
        List of users, role types
    """
    require_authenticated_admin_route()
    if not data_manager.hasPermission(user_info["email"], "manage_team"):
        raise HTTPException(
            403,
            detail="You are not authorized to manage users. Please contact a team lead or project manager.",
        )
    users = data_manager.getUsers(user_info)
    return users


@router.post("/run_cleaning_functions/{location}/{_id}")
def run_cleaning_functions(
    location: str, _id: str, user_info: dict = Depends(authenticate)
):
    """Run cleaning functions on project (not supported yet), record group, or recorde.

    Args:
        location: project (not supported yet), record_group, or record
        _id: the _id of the collection to run the cleaning functions on

    """
    if not data_manager.hasPermission(user_info["email"], "manage_system"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to run cleaning functions. Please contact a team lead or project manager.",
        )

    schema_operation(data_manager.cleanCollection, location, _id, user_info)

    return _id


## admin functions
@router.post("/add_user/{email}")
async def add_user(
    request: Request, email: str, user_info: dict = Depends(authenticate)
):
    """Add user to application database

    Args:
        email: User email address

    Returns:
        user status
    """
    require_authenticated_admin_route()
    req = await request.json()
    team_lead = req.get("team_lead", False)
    sys_admin = req.get("sys_admin", False)
    email = email.lower().replace(" ", "")
    if data_manager.hasPermission(user_info["email"], "add_user"):
        admin_document = data_manager.getDocument(
            "users", {"email": user_info.get("email", "")}
        )
        team = admin_document.get("default_team", None)

        ## check if this user exists already. if not add to database
        new_user = data_manager.getUser(email)
        if new_user is None:
            data_manager.addUser({"email": email}, team, team_lead, sys_admin)
        else:
            # Membership uses teams.users, just like getUsers. A default_team
            # alone does not establish membership and may need repairing.
            resp = data_manager.addUserToTeam(email, team)
            if resp == "already_exists":
                _log.info(f"{email} is already on team {team}")
                raise HTTPException(
                    status_code=406, detail=f"This user is already on this team."
                )
        data_manager.recordHistory(
            "addUser",
            user=user_info["email"],
            query={"email": email, "team": team},
        )
        return "success"
    else:
        raise HTTPException(
            status_code=403, detail=f"User is not authorized to perform this operation"
        )


@router.post("/update_user_roles")
async def update_user_roles(request: Request, user_info: dict = Depends(authenticate)):
    """Update roles for a user

    Args:
        role_category: category of role (team, system)
        new_role: new list of roles
        email: User email address

    Returns:
        result
    """
    require_authenticated_admin_route()
    req = await request.json()
    if not isinstance(req, dict):
        raise HTTPException(
            status_code=400,
            detail=f"Please provide an update and an email in the request body",
        )

    role_category = req.get("role_category", None)
    new_roles = req.get("new_roles", None)
    email = req.get("email", None)
    if role_category not in ROLE_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail="role_category must be one of: system, team",
        )
    require_role_category_access(user_info, [role_category])

    team = data_manager.getUserInfo(user_info["email"])["default_team"]
    if new_roles is not None and isinstance(email, str) and email != "":
        try:
            data_manager.updateUserRole(
                email,
                team,
                role_category,
                new_roles,
                updated_by=user_info["email"],
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return email
    else:
        raise HTTPException(
            status_code=400,
            detail=f"Please provide an update and an email in the request body",
        )


@router.get("/get_schema")
def get_schema(user_info: dict = Depends(authenticate)):
    """Get schema

    Args:

    Returns:
        schema: dict
    """
    if not (
        data_manager.hasPermission(user_info["email"], "manage_schema")
        or data_manager.hasPermission(user_info["email"], "view_schema")
    ):
        raise HTTPException(
            403,
            detail=f"You are not authorized to view schema. Please contact a team lead or project manager.",
        )
    return schema_operation(data_manager.getSchema, user_info)


@router.get("/get_cleaning_functions")
def get_cleaning_functions(user_info: dict = Depends(authenticate)):
    """Get available cleaning function names."""
    if not (
        data_manager.hasPermission(user_info["email"], "manage_schema")
        or data_manager.hasPermission(user_info["email"], "view_schema")
    ):
        raise HTTPException(
            403,
            detail=f"You are not authorized to view schema. Please contact a team lead or project manager.",
        )
    return {"cleaning_functions": list(util.CLEANING_FUNCTIONS.keys())}


@router.get("/get_repo_schema_import")
def get_repo_schema_import(
    source_type: Optional[str] = Query(None),
    ref: Optional[str] = Query(None),
    repo: Optional[str] = Query(None),
    user_info: dict = Depends(authenticate),
):
    source_options = None
    if source_type:
        source_options = {"type": source_type, "ref": ref, "repo": repo}
    return schema_operation(data_manager.getRepoSchemaImport, user_info, source_options)


@router.post("/record_groups/{rg_id}/schema/preview")
async def preview_record_group_schema(
    rg_id: str, request: Request, user_info: dict = Depends(authenticate)
):
    from ogrre.internal.schema_inference import MAX_PAYLOAD_BYTES

    data = await schema_request_body(request, MAX_PAYLOAD_BYTES)
    return await run_in_threadpool(
        schema_operation, data_manager.previewRecordGroupSchema, rg_id, data, user_info
    )


@router.post("/record_groups/{rg_id}/schema/apply")
async def apply_record_group_schema(
    rg_id: str, request: Request, user_info: dict = Depends(authenticate)
):
    from ogrre.internal.schema_inference import MAX_PAYLOAD_BYTES

    data = await schema_request_body(request, MAX_PAYLOAD_BYTES)
    return await run_in_threadpool(
        schema_operation, data_manager.applyRecordGroupSchema, rg_id, data, user_info
    )


@router.post("/preview_repo_schema_import")
async def preview_repo_schema_import(
    request: Request, user_info: dict = Depends(authenticate)
):
    data = await schema_request_body(request)
    return await run_in_threadpool(
        schema_operation, data_manager.previewRepoSchemaImport, data, user_info
    )


@router.post("/apply_repo_schema_import")
async def apply_repo_schema_import(
    request: Request, user_info: dict = Depends(authenticate)
):
    data = await schema_request_body(request)
    return await run_in_threadpool(
        schema_operation, data_manager.applyRepoSchemaImport, data, user_info
    )


@router.get("/get_ogrre_version")
def get_ogrre_version(user_info: dict = Depends(authenticate)):
    """Get backend package and OGRRE dependency version metadata."""
    if not (
        data_manager.hasPermission(user_info.get("email"), "manage_schema")
        or data_manager.hasPermission(user_info.get("email"), "view_schema")
    ):
        raise HTTPException(
            403,
            detail=f"You are not authorized to view schema. Please contact a team lead or project manager.",
        )
    return util.build_ogrre_version_info()


@router.post("/upload_processor_schema")
async def upload_processor_schema(
    name: str = None,
    displayName: str = None,
    processorId: str = None,
    modelId: str = None,
    documentType: str = None,
    img: str = None,
    schema_id: str = None,
    parser_type: str = None,
    file: UploadFile = File(...),
    user_info: dict = Depends(authenticate),
):
    """Upload Schema

    Args:
        name: processor name,
        displayName: display name for processor,
        processorId: google processor id,
        modelId: google model id for primary model,
        documentType: type of document,
        csv_file

    Returns:
        schema: dict
    """
    if not data_manager.hasPermission(user_info["email"], "manage_schema"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to manage schema. Please contact a team lead or project manager.",
        )
    if not name or not displayName or not documentType:
        raise HTTPException(
            400,
            detail="Provide name, displayName, and documentType.",
        )
    schema_meta = {
        "name": name,
        "displayName": displayName,
        "processorId": processorId,
        "modelId": modelId,
        "documentType": documentType,
        "img": img,
        "parser_type": parser_type,
    }
    return await run_in_threadpool(
        schema_operation,
        data_manager.uploadProcessorSchema,
        file=file,
        schema_meta=schema_meta,
        user_info=user_info,
        schema_id=schema_id,
    )


@router.post("/upload_sample_image/{processor_name}")
async def upload_sample_image(
    processor_name: str,
    file: UploadFile = File(...),
    user_info: dict = Depends(authenticate),
):
    schema_operation(data_manager.requireSchemaPermission, user_info)
    schema_operation(data_manager._findUniqueProcessor, {"name": processor_name})
    if not (file.content_type or "").startswith("image/"):
        raise HTTPException(status_code=400, detail="File must be an image.")

    file_bytes = await file.read()
    public_url = util.upload_to_gcs(file_bytes, file.filename, processor_name)

    return {"url": public_url}


@router.get("/get_image_url/{processor_name}")
def get_image_url(processor_name: str, user_info: dict = Depends(authenticate)):
    url = util.generate_file_url(path=f"sample_images/{processor_name}")
    return {"url": url}


@router.post("/update_processor")
async def update_processor(request: Request, user_info: dict = Depends(authenticate)):
    data = await schema_request_body(request)
    return schema_operation(data_manager.updateProcessor, data, user_info)


@router.post("/create_schema")
async def create_schema(request: Request, user_info: dict = Depends(authenticate)):
    data = await schema_request_body(request)
    return schema_operation(data_manager.createSchema, data, user_info)


@router.post("/update_processor_attribute")
async def update_processor_attribute(
    request: Request, user_info: dict = Depends(authenticate)
):
    data = await schema_request_body(request)
    return await run_in_threadpool(
        schema_operation,
        data_manager.updateProcessorAttribute,
        processor_name=data.get("processor_name"),
        field_name=data.get("field_name"),
        updates=data.get("updates", {}),
        user_info=user_info,
        operation=data.get("operation", "update"),
        schema_id=data.get("schema_id"),
    )


@router.post("/update_default_team")
async def update_default_team(
    request: Request, user_info: dict = Depends(authenticate)
):
    """Update user's default team

    Args:
        new_team: new default team

    Returns:
        result
    """
    if REQUIRE_AUTH and not data_manager.hasPermission(
        user_info["email"], "manage_system"
    ):
        raise HTTPException(
            403,
            detail=f"You are not authorized to perform this action. Please contact a team lead or project manager.",
        )

    req = await request.json()
    if not isinstance(req, dict):
        raise HTTPException(
            status_code=400,
            detail=f"Please provide a new team in the request body",
        )

    new_team = req.get("new_team", None)

    if isinstance(new_team, str):
        if not REQUIRE_AUTH:
            team = new_team.strip()
            if team == "":
                raise HTTPException(
                    status_code=400,
                    detail=f"Please provide a new team in the request body",
                )
            if team not in data_manager.fetchTeams():
                raise HTTPException(
                    status_code=404,
                    detail=f"Team not found",
                )
            response = JSONResponse(
                {
                    "team": team,
                    "created_team": False,
                    "added_to_team": False,
                }
            )
            _set_anonymous_team_cookie(response, team)
            return response
        try:
            return data_manager.changeUserTeam(user_info["email"], new_team)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    else:
        raise HTTPException(
            status_code=400,
            detail=f"Please provide a new team in the request body",
        )


@router.post("/change_team")
async def change_team(request: Request, user_info: dict = Depends(authenticate)):
    """Change the current user's default team, creating membership if needed."""
    require_authenticated_admin_route()
    if not data_manager.hasPermission(user_info["email"], "manage_system"):
        raise HTTPException(
            403,
            detail=f"You are not authorized to perform this action. Please contact a team lead or project manager.",
        )

    req = await request.json()
    if not isinstance(req, dict):
        raise HTTPException(
            status_code=400,
            detail=f"Please provide a new team in the request body",
        )

    new_team = req.get("new_team", None)
    if not isinstance(new_team, str):
        raise HTTPException(
            status_code=400,
            detail=f"Please provide a new team in the request body",
        )

    try:
        return data_manager.changeUserTeam(user_info["email"], new_team)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/change_collaborator")
async def change_collaborator(
    request: Request, user_info: dict = Depends(authenticate)
):
    """Change the current user's processor collaborator override."""
    if REQUIRE_AUTH and not data_manager.hasPermission(
        user_info["email"], "system_administration"
    ):
        raise HTTPException(
            403,
            detail=f"You are not authorized to perform this action. Please contact a team lead or project manager.",
        )

    req = await request.json()
    if not isinstance(req, dict):
        raise HTTPException(
            status_code=400,
            detail=f"Please provide a new collaborator in the request body",
        )

    new_collaborator = req.get("new_collaborator", None)
    if not isinstance(new_collaborator, str):
        raise HTTPException(
            status_code=400,
            detail=f"Please provide a new collaborator in the request body",
        )

    if not REQUIRE_AUTH:
        collaborator = new_collaborator.strip()
        if collaborator == "":
            raise HTTPException(
                status_code=400,
                detail=f"Please provide a new collaborator in the request body",
            )
        response = JSONResponse({"collaborator": collaborator})
        _set_anonymous_collaborator_cookie(response, collaborator)
        return response

    try:
        return data_manager.changeUserCollaborator(user_info["email"], new_collaborator)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/fetch_roles", response_model=list)
async def fetch_roles(request: Request, user_info: dict = Depends(authenticate)):
    """Fetch all available roles for a certain category.

    Args:
        role_category: category of role (team, system)

    Returns:
        List containing available roles
    """
    require_authenticated_admin_route()
    role_categories = validate_role_categories(await request.json())
    require_role_category_access(user_info, role_categories)
    resp = data_manager.fetchRoles(role_categories)
    return resp


@router.post("/fetch_permission_catalog", response_model=list)
async def fetch_permission_catalog(
    request: Request, user_info: dict = Depends(authenticate)
):
    """Fetch permissions currently present on system and team roles."""
    require_authenticated_admin_route()
    role_categories = validate_role_categories(await request.json())
    require_role_category_access(user_info, role_categories)
    return data_manager.fetchPermissionCatalog(role_categories)


@router.post("/update_role_permissions")
async def update_role_permissions(
    request: Request, user_info: dict = Depends(authenticate)
):
    """Update the permissions assigned to a system or team role."""
    require_authenticated_admin_route()
    if not data_manager.hasPermission(user_info["email"], "system_administration"):
        raise HTTPException(
            403,
            detail="You are not authorized to manage role permissions. Please contact a system administrator.",
        )

    req = await request.json()
    if not isinstance(req, dict):
        raise HTTPException(
            status_code=400,
            detail="Please provide role_id, category, and permissions in the request body",
        )

    role_id = req.get("role_id", None)
    category = req.get("category", None)
    permissions = req.get("permissions", None)
    if not isinstance(role_id, str) or role_id.strip() == "":
        raise HTTPException(status_code=400, detail="role_id is required")
    if category not in ROLE_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail="category must be one of: system, team",
        )

    try:
        return data_manager.updateRolePermissions(
            role_id.strip(),
            category,
            permissions,
            updated_by=user_info["email"],
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/fetch_teams", response_model=list)
def fetch_teams(user_info: dict = Depends(authenticate)):
    """Fetch all available teams.

    Returns:
        List containing teams
    """
    if REQUIRE_AUTH and not data_manager.hasPermission(
        user_info["email"], "manage_system"
    ):
        raise HTTPException(
            403,
            detail=f"You are not authorized to manage system. Please contact a team lead or project manager.",
        )
    resp = data_manager.fetchTeams()
    return resp


@router.post("/rotate_images/{record_id}")
async def rotate_record_images(
    record_id: str, request: Request, user_info: dict = Depends(authenticate)
):
    """Rotate selected images in a record.

    Args:
        record_id: Record identifier
        request body:
            selectedImageIndices: List of indices of images to rotate
            rotationDegrees: Degrees to rotate (90, 180, or 270)

    Returns:
        Success response with new image URLs
    """
    if not data_manager.hasPermission(user_info["email"], "review_record"):
        raise HTTPException(
            403,
            detail="You are not authorized to rotate images. Please contact a team lead or project manager.",
        )

    try:
        req = await request.json()
        selected_image_indices = req.get("selectedImageIndices", [])
        rotation_degrees = req.get("rotationDegrees", 90)
        rg_id = req.get("recordGroupId")

        if not selected_image_indices or not rg_id:
            raise HTTPException(status_code=400, detail="Missing required parameters")

        # Get the current image URLs
        image_urls = data_manager.getRecordImageFileUrlPairs(record_id, rg_id)
        if not image_urls:
            raise HTTPException(
                status_code=404, detail="No images found for this record"
            )

        # Extract the URLs for the selected images
        selected_image_urls = [image_urls[idx][1] for idx in selected_image_indices]

        # Rotate the images in storage
        rotated_urls = storage_api.rotate_images_in_storage(
            selected_image_urls, rotation_degrees, overwrite=True
        )

        # Extract the filenames from the URLs and build the new image_files list
        # Keep the old filenames for non-rotated images
        new_image_urls = []
        new_image_files = []
        for idx, (filename, url) in enumerate(image_urls):
            if idx in selected_image_indices:
                # For rotated images, keep the original filename
                new_image_files.append(filename)
                new_image_urls.append(url)
            else:
                new_image_files.append(filename)
                new_image_urls.append(url)

        return {
            "success": True,
            "message": "Images rotated successfully",
            "newImageFiles": new_image_files,
            "rotatedUrls": rotated_urls,
            "new_image_urls": new_image_urls,
        }
    except HTTPException:
        raise
    except Exception as e:
        _log.error(f"Error rotating images: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/delete_user/{email}")
def delete_user(email: str, user_info: dict = Depends(authenticate)):
    """Delete user from application database

    Args:
        email: User email address

    Returns:
        result
    """
    require_authenticated_admin_route()
    email = email.lower()
    if data_manager.hasPermission(user_info["email"], "delete"):
        data_manager.deleteUser(email, user_info)
        return {"Deleted", email}

    else:
        raise HTTPException(
            status_code=403, detail=f"User is not authorized to perform this operation"
        )
