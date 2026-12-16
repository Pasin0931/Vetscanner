from dotenv import load_dotenv
import os
from fastapi import APIRouter, Depends, Request, Cookie, HTTPException
from sqlalchemy.orm import Session
from fastapi.responses import (
    RedirectResponse,
    JSONResponse
)
from database import get_db
from auth.oauth import oauth
from auth.auth_service import (
    get_or_create_user,
    create_session,
    delete_session,
    SESSION_EXPIRE_DAYS
)
from auth.auth_dependency import get_current_user
from model import RegisterRequest, LoginRequest, Users as User
from auth.util import hash_password, verify_password

from typing import Optional

load_dotenv()

FRONTEND_URL = os.getenv("FRONTEND_URL")

# set COOKIE_SECURE=true when running on HTTPS (production level)
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "false").lower() == "true"

# set COOKIE_DOMAIN=.yourdomain.com so frontend and backend subdomains share the login cookie
COOKIE_DOMAIN = os.getenv("COOKIE_DOMAIN") or None

router = APIRouter()


@router.get("/google/login")
async def google_login(
    request: Request
):
    redirect_uri = request.url_for(
        "google_callback"
    )

    remember = request.query_params.get("remember_me")
    if remember == "true":
        redirect_uri = f"{redirect_uri}?remember_me=true"

    return await oauth.google.authorize_redirect(request, redirect_uri, prompt="select_account")


@router.get(
    "/google/callback",
    name="google_callback"
)
async def google_callback(request: Request, db: Session = Depends(get_db)):

    token = (
        await oauth.google.authorize_access_token(request)
    )

    userinfo = token["userinfo"]

    user = get_or_create_user(
        db=db,
        email=userinfo["email"],
        name=userinfo["name"],
        provider_id=userinfo["sub"]
    )

    remember = request.query_params.get("remember_me") == "true"
    expire_days = 30 if remember else SESSION_EXPIRE_DAYS

    session_id = create_session(db, user.id, expire_days=expire_days)

    # Go straight into the app after Google login
    response = RedirectResponse(url=f"{FRONTEND_URL}/dashboard")

    if remember:
        response.set_cookie(
            key="session_id",
            value=session_id,
            httponly=True,
            secure=COOKIE_SECURE,
            domain=COOKIE_DOMAIN,
            samesite="lax",
            max_age=2592000
        )
    else:
        response.set_cookie(
            key="session_id",
            value=session_id,
            httponly=True,
            secure=COOKIE_SECURE,
            domain=COOKIE_DOMAIN,
            samesite="lax"
        )

    return response


@router.post("/logout")
def logout(
    session_id: Optional[str] = Cookie(None),
    db: Session = Depends(get_db)
):

    if session_id:
        delete_session(db, session_id)

    response = JSONResponse(
        {
            "message": "logout success"
        }
    )

    response.delete_cookie("session_id", domain=COOKIE_DOMAIN)

    return response

@router.post("/register")
def register(
    body: RegisterRequest,
    db: Session = Depends(get_db)
):
    if db.query(User).filter(User.email == body.email).first():
        raise HTTPException(status_code=400, detail="Email already exists")

    user = User(
        email=body.email,
        name=body.name,
        password=hash_password(body.password),
        provider="local"
    )

    db.add(user)
    db.commit()

    return {
        "message": "register success"
    }

@router.post("/login")
def login(
    body: LoginRequest,
    db: Session = Depends(get_db)
):
    user = (
        db.query(User)
        .filter(User.email == body.email)
        .first()
    )

    if not user:
        raise HTTPException(status_code=401, detail="invalid credentials")

    # Google accounts have no password
    if not user.password:
        raise HTTPException(status_code=401, detail="This email uses Google login")

    if not verify_password(body.password, user.password): 
        raise HTTPException(status_code=401, detail="invalid credentials")

    expire_days = 30 if body.remember_me else SESSION_EXPIRE_DAYS
    session_id = create_session(db, user.id, expire_days=expire_days)

    response = JSONResponse(
        {
            "message": "login success"
        }
    )

    if body.remember_me:
        response.set_cookie(
            key="session_id",
            value=session_id,
            httponly=True,
            secure=COOKIE_SECURE,
            domain=COOKIE_DOMAIN,
            samesite="lax",
            max_age=2592000
        )
    else:
        response.set_cookie(
            key="session_id",
            value=session_id,
            httponly=True,
            secure=COOKIE_SECURE,
            domain=COOKIE_DOMAIN,
            samesite="lax"
        )

    return response

@router.get("/me")
def me(
    current_user=Depends(get_current_user)
):
    return {
        "id": current_user.id,
        "email": current_user.email,
        "name": current_user.name
    }