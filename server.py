import json
import os
import re
import secrets
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import uvicorn
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR)))
UPLOADS_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "rise.db"

MAX_UPLOAD_SIZE = 500 * 1024 * 1024  # 500 МБ
CHUNK_SIZE = 1024 * 1024  # 1 МБ

ALLOWED_LEAGUES = {"FTC", "FLL"}
ALLOWED_TYPES = {"Уроки", "CAD", "Код", "Портфолио"}

STATIC_DIR.mkdir(parents=True, exist_ok=True)
DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)


def get_admin_password() -> str:
    password = os.environ.get("ADMIN_PASSWORD")
    if not password:
        raise RuntimeError("ADMIN_PASSWORD environment variable must be set")
    return password


@contextmanager
def get_db():
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS materials (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                league TEXT NOT NULL,
                type TEXT NOT NULL,
                description TEXT NOT NULL,
                quiz TEXT NOT NULL DEFAULT '[]',
                cover_stored TEXT NOT NULL DEFAULT '',
                file_stored TEXT NOT NULL DEFAULT '',
                file_original TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.commit()


init_db()

app = FastAPI(title="RISE Academy — FLL & FTC Hub")


def verify_admin(
    x_admin_password: Optional[str] = Header(default=None, alias="X-Admin-Password")
) -> None:
    expected = get_admin_password()
    if not x_admin_password or not secrets.compare_digest(
        x_admin_password.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="Неверный пароль администратора")


def sanitize_extension(filename: Optional[str]) -> str:
    if not filename:
        return ""
    ext = Path(filename).suffix.lower()
    if re.fullmatch(r"\.[a-z0-9]{1,15}", ext):
        return ext
    return ""


async def save_upload_file(upload: UploadFile) -> str:
    ext = sanitize_extension(upload.filename)
    stored_name = f"{uuid.uuid4().hex}{ext}"
    dest_path = UPLOADS_DIR / stored_name
    total_bytes = 0

    try:
        with open(dest_path, "wb") as out_file:
            while True:
                chunk = await upload.read(CHUNK_SIZE)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_UPLOAD_SIZE:
                    raise HTTPException(
                        status_code=413,
                        detail="Размер файла превышает допустимый лимит в 500 МБ",
                    )
                out_file.write(chunk)
    except Exception:
        if dest_path.exists():
            try:
                dest_path.unlink()
            except OSError:
                pass
        raise
    finally:
        await upload.close()

    return stored_name


def parse_and_validate_quiz(raw_quiz: str) -> str:
    try:
        parsed = json.loads(raw_quiz or "[]")
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Поле quiz содержит некорректный JSON")

    if not isinstance(parsed, list):
        raise HTTPException(status_code=400, detail="Поле quiz должно быть массивом вопросов")

    cleaned_questions: List[Dict[str, Any]] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        q_text = str(item.get("text", "")).strip()
        raw_options = item.get("options")
        if not q_text or not isinstance(raw_options, list):
            continue

        try:
            orig_correct = int(item.get("correct", 0))
        except (TypeError, ValueError):
            orig_correct = 0

        filtered_options: List[str] = []
        mapped_correct = 0
        for idx, opt in enumerate(raw_options):
            opt_text = str(opt).strip()
            if opt_text:
                if idx == orig_correct:
                    mapped_correct = len(filtered_options)
                filtered_options.append(opt_text)

        if len(filtered_options) < 2:
            continue

        if mapped_correct < 0 or mapped_correct >= len(filtered_options):
            mapped_correct = 0

        cleaned_questions.append(
            {
                "text": q_text,
                "options": filtered_options,
                "correct": mapped_correct,
            }
        )

    return json.dumps(cleaned_questions, ensure_ascii=False)


def serialize_material(row: sqlite3.Row) -> Dict[str, Any]:
    try:
        quiz_list = json.loads(row["quiz"]) if row["quiz"] else []
    except json.JSONDecodeError:
        quiz_list = []

    cover_url = f"/uploads/{row['cover_stored']}" if row["cover_stored"] else ""
    file_url = f"/api/materials/{row['id']}/file" if row["file_stored"] else ""

    return {
        "id": row["id"],
        "title": row["title"],
        "league": row["league"],
        "type": row["type"],
        "description": row["description"],
        "quiz": quiz_list,
        "cover": cover_url,
        "file": file_url,
        "fileName": row["file_original"] or "",
    }


@app.get("/api/check")
def check_auth(_: None = Depends(verify_admin)) -> Dict[str, bool]:
    return {"ok": True}


@app.get("/api/materials")
def list_materials() -> List[Dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM materials ORDER BY id DESC"
        ).fetchall()
    return [serialize_material(row) for row in rows]


@app.post("/api/materials")
async def create_material(
    title: str = Form(...),
    league: str = Form(...),
    type: str = Form(...),
    description: str = Form(""),
    quiz: str = Form("[]"),
    cover: Optional[UploadFile] = File(default=None),
    file: Optional[UploadFile] = File(default=None),
    _: None = Depends(verify_admin),
) -> Dict[str, Any]:
    clean_title = title.strip()
    if not clean_title:
        raise HTTPException(status_code=400, detail="Название материала обязательно")

    if league not in ALLOWED_LEAGUES:
        raise HTTPException(
            status_code=400,
            detail="Недопустимая лига. Разрешены только: FTC, FLL",
        )

    if type not in ALLOWED_TYPES:
        raise HTTPException(
            status_code=400,
            detail="Недопустимый тип. Разрешены: Уроки, CAD, Код, Портфолио",
        )

    clean_description = description.strip()
    validated_quiz_json = parse_and_validate_quiz(quiz)

    cover_stored = ""
    file_stored = ""
    file_original = ""

    try:
        if cover and cover.filename:
            if cover.content_type and not cover.content_type.startswith("image/"):
                raise HTTPException(
                    status_code=400,
                    detail="Обложка должна быть изображением",
                )
            cover_stored = await save_upload_file(cover)

        if file and file.filename:
            file_original = Path(file.filename).name
            file_stored = await save_upload_file(file)

        with get_db() as conn:
            cursor = conn.execute(
                """
                INSERT INTO materials (
                    title, league, type, description, quiz,
                    cover_stored, file_stored, file_original
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_title,
                    league,
                    type,
                    clean_description,
                    validated_quiz_json,
                    cover_stored,
                    file_stored,
                    file_original,
                ),
            )
            material_id = cursor.lastrowid
            conn.commit()
            row = conn.execute(
                "SELECT * FROM materials WHERE id = ?", (material_id,)
            ).fetchone()

        return serialize_material(row)

    except Exception:
        for saved in (cover_stored, file_stored):
            if saved:
                p = UPLOADS_DIR / saved
                if p.exists():
                    try:
                        p.unlink()
                    except OSError:
                        pass
        raise


@app.get("/api/materials/{material_id}/file")
def download_material_file(material_id: int) -> FileResponse:
    with get_db() as conn:
        row = conn.execute(
            "SELECT file_stored, file_original FROM materials WHERE id = ?",
            (material_id,),
        ).fetchone()

    if not row or not row["file_stored"]:
        raise HTTPException(status_code=404, detail="Файл для этого материала не найден")

    file_path = UPLOADS_DIR / row["file_stored"]
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Файл отсутствует на сервере")

    original_name = row["file_original"] or row["file_stored"]
    ascii_fallback = re.sub(r"[^\x20-\x7E]", "_", original_name).replace('"', "_")
    if not ascii_fallback.strip("_"):
        ascii_fallback = row["file_stored"]
    encoded_utf8 = quote(original_name, safe="")

    headers = {
        "Content-Disposition": (
            f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded_utf8}"
        )
    }

    return FileResponse(
        path=str(file_path),
        media_type="application/octet-stream",
        headers=headers,
    )


app.mount("/uploads", StaticFiles(directory=str(UPLOADS_DIR)), name="uploads")
app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")


if __name__ == "__main__":
    for html_name in ("index.html", "admin.html"):
        root_html = BASE_DIR / html_name
        static_html = STATIC_DIR / html_name
        if root_html.exists() and not static_html.exists():
            shutil.copy2(root_html, static_html)

    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)