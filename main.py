import os
import json
import re
import requests

from fastapi import FastAPI, UploadFile, File, Form, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
import firebase_admin
from firebase_admin import credentials, auth, firestore

app = FastAPI(title="GETORA PLAY API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

DEVELOPER_EMAIL = "a46074169@gmail.com"
GITHUB_REPOSITORY = os.getenv(
    "GITHUB_REPOSITORY",
    "a66465678-lgtm/GETORA-PLAY"
)
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")


def initialize_firebase():
    if firebase_admin._apps:
        return

    service_account_json = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON")
    if not service_account_json:
        raise RuntimeError("Firebase service account is not configured")

    credentials_data = json.loads(service_account_json)
    credential = credentials.Certificate(credentials_data)
    firebase_admin.initialize_app(credential)


def get_database():
    initialize_firebase()
    return firestore.client()


def verify_developer(authorization: str | None):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Authentication required")

    token = authorization.split(" ", 1)[1]

    try:
        initialize_firebase()
        decoded = auth.verify_id_token(token)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid login token")

    if decoded.get("email") != DEVELOPER_EMAIL:
        raise HTTPException(status_code=403, detail="Developer access only")

    return decoded


def github_headers():
    if not GITHUB_TOKEN:
        raise HTTPException(status_code=500, detail="GitHub is not configured")

    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def github_request(method, url, **kwargs):
    response = requests.request(
        method,
        url,
        headers=github_headers(),
        timeout=120,
        **kwargs
    )

    if not response.ok:
        raise HTTPException(
            status_code=502,
            detail=f"GitHub error: {response.text[:500]}"
        )

    if response.content:
        return response.json()

    return {}


def safe_package_name(package_name: str):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", package_name):
        raise HTTPException(status_code=400, detail="Invalid package name")
    return package_name


@app.get("/health")
def health():
    return {"status": "ok", "service": "GETORA PLAY API"}


@app.post("/publish")
async def publish_app(
    authorization: str | None = Header(default=None),
    apk: UploadFile = File(...),
    icon: UploadFile | None = File(None),
    packageName: str = Form(...),
    name: str = Form(...),
    description: str = Form(""),
    iconUrl: str = Form(""),
    latestVersionName: str = Form(...),
    latestVersionCode: int = Form(...),
    releaseNotes: str = Form(""),
    listingType: str = Form("app"),
    previousPackageName: str = Form(""),
):
    verify_developer(authorization)

    packageName = safe_package_name(packageName)
    if listingType not in ("app", "game"):
        raise HTTPException(status_code=400, detail="Invalid listing type")

    if latestVersionCode <= 0:
        raise HTTPException(status_code=400, detail="Invalid version code")

    if not apk.filename or not apk.filename.lower().endswith(".apk"):
        raise HTTPException(status_code=400, detail="Please upload an APK file")

    # Определяем размер APK без чтения всего файла в оперативную память.
    await apk.seek(0)
    apk.file.seek(0, os.SEEK_END)
    apk_size = apk.file.tell()
    apk.file.seek(0)

    icon_data = None
    icon_asset_name = None

    if icon is not None and icon.filename:
        icon_extension = os.path.splitext(icon.filename)[1].lower()
        if icon_extension not in [".png", ".jpg", ".jpeg", ".webp"]:
            raise HTTPException(status_code=400, detail="Icon must be PNG, JPG or WebP")

        icon_data = await icon.read()
        if not icon_data:
            raise HTTPException(status_code=400, detail="Icon file is empty")
        if len(icon_data) > 10 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Icon is larger than 10 MB")

        icon_asset_name = f"{packageName}-icon{icon_extension}"

    if apk_size <= 0:
        raise HTTPException(status_code=400, detail="APK file is empty")

    # Лимит приложения — 1.5 GiB; GitHub Release assets имеют отдельные ограничения.
    if apk_size > int(1.5 * 1024 * 1024 * 1024):
        raise HTTPException(status_code=413, detail="APK is larger than 1.5 GB")

    tag_prefix = "game-" if listingType == "game" else ""
    tag = f"{tag_prefix}{packageName}-v{latestVersionCode}"
    asset_name = f"{packageName}-{latestVersionCode}.apk"

    base_url = (
        f"https://api.github.com/repos/{GITHUB_REPOSITORY}/releases"
    )

    releases = github_request("GET", base_url)

    release = next(
        (item for item in releases if item.get("tag_name") == tag),
        None
    )

    if release:
        release_id = release["id"]

        for asset in release.get("assets", []):
            if asset.get("name") in [asset_name, icon_asset_name]:
                github_request(
                    "DELETE",
                    f"{base_url}/assets/{asset['id']}"
                )

        release = github_request(
            "PATCH",
            f"{base_url}/{release_id}",
            json={
                "name": f"{name} {latestVersionName}",
                "body": releaseNotes,
                "draft": False,
                "prerelease": False,
            },
        )
    else:
        release = github_request(
            "POST",
            base_url,
            json={
                "tag_name": tag,
                "name": f"{name} {latestVersionName}",
                "body": releaseNotes,
                "draft": False,
                "prerelease": False,
            },
        )

    upload_url = release["upload_url"].split("{", 1)[0]
    upload_response = requests.post(
        upload_url,
        params={"name": asset_name},
        headers={
            **github_headers(),
            "Content-Type": "application/vnd.android.package-archive",
        },
        data=apk.file,
        timeout=900,
    )

    if not upload_response.ok:
        raise HTTPException(
            status_code=502,
            detail=f"APK upload failed: {upload_response.text[:500]}"
        )

    uploaded_asset = upload_response.json()
    apk_url = uploaded_asset["browser_download_url"]
    final_icon_url = iconUrl

    if icon_data is not None and icon_asset_name is not None:
        icon_upload_response = requests.post(
            upload_url,
            params={"name": icon_asset_name},
            headers={
                **github_headers(),
                "Content-Type": icon.content_type or "application/octet-stream",
            },
            data=icon_data,
            timeout=120,
        )

        if not icon_upload_response.ok:
            raise HTTPException(
                status_code=502,
                detail=f"Icon upload failed: {icon_upload_response.text[:500]}"
            )

        final_icon_url = icon_upload_response.json()["browser_download_url"]

    database = get_database()

    target_collection = "games" if listingType == "game" else "apps"
    database.collection(target_collection).document(packageName).set({
        "packageName": packageName,
        "name": name,
        "description": description,
        "iconUrl": final_icon_url,
        "apkUrl": apk_url,
        "latestVersionName": latestVersionName,
        "latestVersionCode": latestVersionCode,
        "releaseNotes": releaseNotes,
        "publishedAt": firestore.SERVER_TIMESTAMP,
        "isPublished": True,
    })

    # Если разработчик изменил идентификатор пакета, удаляем старую запись
    # из той же категории после успешной публикации новой версии.
    previousPackageName = previousPackageName.strip()
    if previousPackageName and previousPackageName != packageName:
        previousPackageName = safe_package_name(previousPackageName)
        database.collection(target_collection).document(previousPackageName).delete()

    return {
        "success": True,
        "message": "Game published successfully" if listingType == "game" else "App published successfully",
        "listingType": listingType,
        "apkUrl": apk_url,
        "packageName": packageName,
    }


@app.delete("/listings/{listing_type}/{package_name}")
def delete_listing(
    listing_type: str,
    package_name: str,
    authorization: str | None = Header(default=None),
):
    verify_developer(authorization)
    package_name = safe_package_name(package_name)

    if listing_type not in ("app", "game"):
        raise HTTPException(status_code=400, detail="Invalid listing type")

    base_url = f"https://api.github.com/repos/{GITHUB_REPOSITORY}/releases"
    releases = github_request("GET", base_url)
    tag_prefix = f"game-{package_name}-v" if listing_type == "game" else f"{package_name}-v"

    for release in releases:
        tag = release.get("tag_name", "")
        if tag.startswith(tag_prefix):
            github_request("DELETE", f"{base_url}/{release['id']}")

    database = get_database()
    collection_name = "games" if listing_type == "game" else "apps"
    database.collection(collection_name).document(package_name).delete()

    return {
        "success": True,
        "message": "Game deleted" if listing_type == "game" else "App deleted",
        "listingType": listing_type,
        "packageName": package_name,
    }


@app.delete("/apps/{package_name}")
def delete_app_legacy(
    package_name: str,
    authorization: str | None = Header(default=None),
):
    return delete_listing("app", package_name, authorization)
