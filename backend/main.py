from fastapi import FastAPI, Depends, HTTPException, Request, UploadFile, File, Form
from sqlalchemy.orm import Session
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response

from database import base, SessionLocal, engine, get_db
from auth.auth_router import router
from starlette.middleware.sessions import SessionMiddleware
from auth.auth_dependency import get_current_user
import os
from dotenv import load_dotenv

from model import Users, Patients, Scan_Logs, Images
from upgrade_ids import upgrade_ids

from scan_lib import process_slide, generate_pdf_report
from contextlib import asynccontextmanager
import glob
import shutil
import tempfile
import json
import threading
import uuid
from urllib.parse import quote

from cloudinary_api import config
from cloudinary_api.upload import router as upload_router
from cloudinary_api.service import delete_image, upload_pdf, delete_pdf
from rate_limit import RateLimitMiddleware, create_rate_limiter_from_env

load_dotenv()


upgrade_ids(engine)
base.metadata.create_all(bind=engine)

ALLOWed_FILE_TYPE = [".svs", ".tiff", ".tif", ".ndpi"]
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:3000")


@asynccontextmanager
async def lifespan(app: FastAPI):
    clean_up_interrupted_scans()
    yield


app = FastAPI(lifespan=lifespan)

rate_limiter = create_rate_limiter_from_env()

app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("SESSION_SECRET_KEY"),
)

# Added before CORSMiddleware so CORS headers are still included on 429 responses
app.add_middleware(
    RateLimitMiddleware,
    limiter=rate_limiter,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        FRONTEND_URL,
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "Content-Disposition",
        "X-RateLimit-Limit",
        "X-RateLimit-Remaining",
        "X-RateLimit-Reset",
        "Retry-After",
    ],  # lets the browser read the report file name and rate-limit metadata
)

app.include_router(upload_router)


# Auth ========================================================================================================================================================
app.include_router(
    router,
    prefix="/auth",
    tags=["Auth"]
)
# @app.post("/auth/login")
# def user_login():
#     return {"message": "login"}

# @app.post("/auth/register")
# def user_registration():
#     return {"message": "register"}

# @app.post("/auth/logout")
# def user_logout():
#     return {"message": "logout"}

# # admin authority (delete later when finished)
# @app.delete("/auth/login")
# def nuke_users():
#     return {"message": "user nuked"}

# Patients ========================================================================================================================================================
@app.get("/patients")
def get_all_patients(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    return db.query(Patients).filter(Patients.user_id == current_user.id).order_by(Patients.created_at, Patients.id).all()

@app.get("/patients/{patient_id}")
def get_patient(patient_id: str, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    patient = db.query(Patients).filter(
        Patients.id == patient_id,
        Patients.user_id == current_user.id
    ).first()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    return patient

@app.post("/patients")
def create_patient(name_: str, breed_: str, age_: int, weight_: float, gender_: str, description_: str, species_: str, potrait_: str, status_: str, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    new_patient = Patients(
        name=name_,
        breed=breed_,
        age=age_,
        weight=weight_,
        gender=gender_,
        description=description_,
        species=species_,
        patient_portrait=potrait_,
        status=status_,
        user_id=current_user.id
    )
    db.add(new_patient)
    db.commit()
    db.refresh(new_patient)
    return {"message": "patients added to db", "id": new_patient.id}

@app.put("/patients/{patient_id}")
def edit_patient(name_: str, breed_: str, age_: int, weight_: float, gender_: str, description_: str, species_: str, potrait_: str, status_: str, patient_id: str, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    this_ = db.query(Patients).filter(Patients.user_id == current_user.id, Patients.id == patient_id).first()
    if not this_:
        raise HTTPException(status_code=404, detail="Patient not found")
    this_.name = name_
    this_.breed = breed_
    this_.age = age_
    this_.weight = weight_
    this_.gender = gender_
    this_.description = description_
    this_.species = species_
    this_.patient_portrait = potrait_
    this_.status = status_
    db.commit()
    return {"message": "patient updated"}

def _delete_reports(logs):
    # If Cloudinary fails, stop before the database is touched so the user can try again
    for log in logs:
        if not log.pdf_report:
            continue
        try:
            delete_pdf(log.pdf_report)
        except Exception as e:
            print(f"Report of scan {log.id} was not deleted: {e}")
            raise HTTPException(status_code=502, detail="Could not delete the report from Cloudinary. Please try again.")


@app.delete("/patients/{patient_id}")
def delete_patient(patient_id: str, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    this_ = db.query(Patients).filter(Patients.user_id == current_user.id, Patients.id == patient_id).first()
    if not this_:
        raise HTTPException(status_code=404, detail="Patient not found")

    _delete_reports(db.query(Scan_Logs).filter(Scan_Logs.patient_id == patient_id).all())

    images = db.query(Images).filter(Images.pet_id == patient_id).all()
    for img in images:
        delete_image(img.public_id)
        db.delete(img)

    db.query(Scan_Logs).filter(Scan_Logs.patient_id == patient_id).delete()

    db.delete(this_)
    db.commit()
    return {"message": "patient deleted"}

@app.delete("/patients")
def nuke_patients(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    this_ = db.query(Patients).filter(Patients.user_id == current_user.id).all()
    if not this_:
        raise HTTPException(status_code=404, detail="No patients")

    patient_ids = [i.id for i in this_]

    _delete_reports(db.query(Scan_Logs).filter(Scan_Logs.patient_id.in_(patient_ids)).all())

    images = db.query(Images).filter(Images.pet_id.in_(patient_ids)).all()
    for img in images:
        delete_image(img.public_id)

    db.query(Images).filter(Images.pet_id.in_(patient_ids)).delete(synchronize_session=False)
    db.query(Scan_Logs).filter(Scan_Logs.patient_id.in_(patient_ids)).delete(synchronize_session=False)
    db.query(Patients).filter(Patients.user_id == current_user.id).delete(synchronize_session=False)
    db.commit()
    return {"message": "patients nuked"}

# History Logs ========================================================================================================================================================
@app.get("/histories")
def get_all_logs(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    logs = (
        db.query(Scan_Logs)
        .join(Patients, Scan_Logs.patient_id == Patients.id)
        .filter(Patients.user_id == current_user.id)
        .order_by(Scan_Logs.created_at, Scan_Logs.id)
        .all()
    )

    return [{"id": log.id,
             "patient_id": log.patient_id,
             "patient": log.patient.name,

             "result": json.loads(log.result) if log.result else {},
             "status": log.status,

             "confidence_score": log.confidence_score,
             "pdf_report": log.pdf_report,
             "created_at": log.created_at } for log in logs]

@app.get("/histories/{history_id}")
def get_history(history_id: str, current_user=Depends(get_current_user)):
    return {"message": f"Return history {history_id} if belongs to user id {current_user.id}"}

@app.get("/histories/patient/{patient_id}")
def get_patient_histories(patient_id: str, current_user=Depends(get_current_user)):
    return {"message": f"Return all histories for patient id {patient_id} of user id {current_user.id}"}

@app.post("/histories/upload")
def upload_scan(current_user=Depends(get_current_user)):
    return {"message": f"Upload scan into db"}

@app.delete("/histories/{history_id}")
def delete_history(history_id: str, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    log = (
        db.query(Scan_Logs)
        .join(Patients, Scan_Logs.patient_id == Patients.id)
        .filter(Patients.user_id == current_user.id, Scan_Logs.id == history_id)
        .first()
    )

    if not log:
        raise HTTPException(status_code=404, detail="Current history not found")

    # Cloudinary Deletion
    _delete_reports([log])

    # Log Deletion
    db.delete(log)
    db.commit()

    return {"message": "patient deleted"}

@app.delete("/histories")
def nuke_history(current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    logs = (
        db.query(Scan_Logs)
        .join(Patients, Scan_Logs.patient_id == Patients.id)
        .filter(Patients.user_id == current_user.id)
        .all()
    )

    if not logs:
        raise HTTPException(status_code=404, detail="No past history")

    # Cloudinary Deletion
    _delete_reports(logs)

    # Logs Deletion
    log_ids = [i.id for i in logs]
    db.query(Scan_Logs).filter( Scan_Logs.id.in_(log_ids)).delete(synchronize_session=False)
    db.commit()

    return {"message": f"Nuke history logs db"}

# Reports load process ============================================================================
# Cloudflare blocks requests over 100 MB and waits at most 100 seconds, so:
#   1. the browser sends the slide in small pieces (start -> chunk -> finish)
#   2. the scan runs in the background, and the browser checks /status until it's done

UPLOADS = {}       # upload_id -> {"user_id", "patient_id", "path"}
SCAN_ERRORS = {}   # scan_id -> error message, shown to the user on failure


def _report_path(scan_id: str) -> str:
    return os.path.join(tempfile.gettempdir(), f"report_{scan_id}.pdf")


def clean_up_interrupted_scans():
    # Scans run inside this process, so any still "processing" at startup died with the last one
    db = SessionLocal()
    try:
        for scan_log in db.query(Scan_Logs).filter(Scan_Logs.status == "processing").all():
            scan_log.status = "failed"
            SCAN_ERRORS[scan_log.id] = "The server restarted during this scan. Please scan again."
        db.commit()
    finally:
        db.close()

    # Their slide files are useless now, and can be up to 5 GB each
    for path in glob.glob(os.path.join(tempfile.gettempdir(), "upload_" + "[0-9a-f]" * 32 + ".*")):
        try:
            os.remove(path)
        except OSError as e:
            print(f"Could not remove {path}: {e}")


def _get_upload(upload_id: str, user_id: str) -> dict:
    upload = UPLOADS.get(upload_id)
    if not upload or upload["user_id"] != user_id:
        raise HTTPException(status_code=404, detail="Upload not found")
    return upload


def _get_own_scan(db: Session, scan_id: str, user_id: str):
    scan_log = (
        db.query(Scan_Logs)
        .join(Patients, Scan_Logs.patient_id == Patients.id)
        .filter(Scan_Logs.id == scan_id, Patients.user_id == user_id)
        .first()
    )
    if not scan_log:
        raise HTTPException(status_code=404, detail="Scan not found")
    return scan_log


def _run_scan(scan_id: str, slide_path: str, patient_name: str):
    # Runs in its own thread, so it needs its own database session
    db = SessionLocal()
    scan_log = db.query(Scan_Logs).filter(Scan_Logs.id == scan_id).first()
    pdf_url = None
    try:
        # Run the actual segmentation + classification pipeline (takes minutes)
        result = process_slide(slide_path)

        # report break down
        scan_log.xray_image = result["thumbnail"]  # annotated thumbnail, base64
        scan_log.result = json.dumps({
            "tumor_detected": result["tumor_detected"],
            "diagnosis": result["diagnosis"],
            "tumor_tile_count": result["tumor_tile_count"],
            # "vote_breakdown": result.get("vote_breakdown"),
            "message": result["message"],
        })
        scan_log.confidence_score = result["confidence_score"]

        pdf_bytes = generate_pdf_report(result, patient_name, scan_id)

        filename = f"scan_report_{patient_name}_{scan_id}"
        pdf_upload = upload_pdf(pdf_bytes, filename)
        pdf_url = pdf_upload["url"]
        scan_log.pdf_report = pdf_url

        # Keep the pdf until the browser downloads it
        with open(_report_path(scan_id), "wb") as f:
            f.write(pdf_bytes)

        scan_log.status = "completed"
        db.commit()

    except Exception as e:
        print(f"Scan {scan_id} failed: {e}")
        db.rollback()

        # Nothing was saved, so don't leave the pdf behind
        if pdf_url:
            try:
                delete_pdf(pdf_url)
            except Exception as delete_error:
                print(f"Report of scan {scan_id} was not deleted: {delete_error}")
        if os.path.exists(_report_path(scan_id)):
            os.remove(_report_path(scan_id))

        # The record is gone if the user deleted it during the scan
        scan_log = db.query(Scan_Logs).filter(Scan_Logs.id == scan_id).first()
        if scan_log:
            SCAN_ERRORS[scan_id] = str(e)
            scan_log.status = "failed"
            db.commit()

    finally:
        # discard the slide file after finished
        if os.path.exists(slide_path):
            os.remove(slide_path)
        db.close()


@app.post("/scan/upload/start")
def start_upload(patient_id: str = Form(...), filename: str = Form(...), current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    patient = db.query(Patients).filter(Patients.id == patient_id, Patients.user_id == current_user.id).first()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found !")

    # validate file type
    _, ext = os.path.splitext(filename.lower())
    if ext not in ALLOWed_FILE_TYPE:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '{ext}'. Allowed: {' '.join(ALLOWed_FILE_TYPE)}"
        )

    upload_id = uuid.uuid4().hex
    path = os.path.join(tempfile.gettempdir(), f"upload_{upload_id}{ext}")
    open(path, "wb").close()

    UPLOADS[upload_id] = {"user_id": current_user.id, "patient_id": patient_id, "path": path}
    return {"upload_id": upload_id}


@app.post("/scan/upload/{upload_id}/chunk")
def upload_chunk(upload_id: str, offset: int = Form(...), chunk: UploadFile = File(...), current_user=Depends(get_current_user)):
    upload = _get_upload(upload_id, current_user.id)

    size = os.path.getsize(upload["path"])
    if offset > size:
        raise HTTPException(status_code=409, detail="An earlier piece is missing")

    with open(upload["path"], "r+b") as f:
        f.truncate(offset)  # a retried piece replaces the failed one
        f.seek(offset)
        shutil.copyfileobj(chunk.file, f)

    return {"received": os.path.getsize(upload["path"])}


@app.post("/scan/upload/{upload_id}/finish")
def finish_upload(upload_id: str, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    upload = _get_upload(upload_id, current_user.id)
    UPLOADS.pop(upload_id, None)

    patient = db.query(Patients).filter(Patients.id == upload["patient_id"]).first()

    # crash mid-scan still leaves a record rather than all gone
    scan_log = Scan_Logs(
        patient_id=patient.id,
        xray_image="",  # filled in with the annotated thumbnail after processing
        status="processing",
        model_version="UNet_resnet18_512_2 + efficientnet_1024_0",
    )
    db.add(scan_log)
    db.commit()
    db.refresh(scan_log)

    threading.Thread(target=_run_scan, args=(scan_log.id, upload["path"], patient.name), daemon=True).start()

    return {"scan_id": scan_log.id}


@app.get("/scan/{scan_id}/status")
def scan_status(scan_id: str, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    scan_log = _get_own_scan(db, scan_id, current_user.id)
    return {"status": scan_log.status, "error": SCAN_ERRORS.get(scan_id)}


@app.get("/scan/{scan_id}/report")
def scan_report(scan_id: str, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    scan_log = _get_own_scan(db, scan_id, current_user.id)

    path = _report_path(scan_id)
    if scan_log.status != "completed" or not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Report not ready")

    with open(path, "rb") as f:
        pdf_bytes = f.read()
    os.remove(path)

    filename = f"scan_report_{scan_log.patient.name}_{scan_id}"

    # Headers only allow plain English letters, so Thai names go in the encoded filename*
    ascii_name = f"scan_report_{scan_id}.pdf"
    utf8_name = quote(f"{filename}.pdf")
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}"
        }
    )
