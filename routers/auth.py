"""用户认证路由"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from db.engine import get_db
from db.models import User
from schemas.auth import Token, UserLogin, UserRegister
from security.auth import get_current_user
from services.auth_service import (
    InvalidCredentialsError,
    UsernameAlreadyExistsError,
    authenticate_user,
    register_user,
)

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


@router.post("/register", status_code=status.HTTP_201_CREATED)
def register(user_in: UserRegister, db: Session = Depends(get_db)):
    """用户注册"""
    try:
        new_user = register_user(db, user_in.username, user_in.password)
    except UsernameAlreadyExistsError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"message": "注册成功", "user_id": new_user.id}


@router.post("/login", response_model=Token)
def login(user_in: UserLogin, db: Session = Depends(get_db)):
    """用户登录并返回 JWT"""
    try:
        access_token = authenticate_user(db, user_in.username, user_in.password)
    except InvalidCredentialsError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(e),
            headers={"WWW-Authenticate": "Bearer"},
        )
    return {"access_token": access_token, "token_type": "bearer"}


@router.get("/me")
async def read_users_me(current_user: User = Depends(get_current_user)):
    """获取当前登录用户信息"""
    return {
        "id": current_user.id,
        "username": current_user.username,
        "role": getattr(current_user, "role", "admin"),
    }
