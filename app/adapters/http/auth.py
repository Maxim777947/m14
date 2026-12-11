"""HTTP-эндпоинты для входа через Telegram и чтения профиля."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from app.application.auth import SECRET_PATTERN, AuthService, LoginRequest, SessionService
from app.domain.auth import Account, AccountUsage

bearer = HTTPBearer(auto_error=False)


def invalid_session() -> HTTPException:
    """Сформировать ошибку для отсутствующей или недействительной сессии."""
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED, "Требуется действительный токен", headers={"WWW-Authenticate": "Bearer"}
    )


class ExchangeRequest(BaseModel):
    """Токен запроса и секрет клиента, начавшего вход."""

    token: str = Field(pattern=SECRET_PATTERN)
    exchange_secret: str = Field(pattern=SECRET_PATTERN)


class PendingResponse(BaseModel):
    """Бот ещё не подтвердил запрос."""

    status: Literal["pending"] = "pending"


class TokenResponse(BaseModel):
    """Токен API для подтверждённого запроса."""

    access_token: str
    token_type: Literal["bearer"] = "bearer"


def create_auth_router(auth: AuthService, sessions: SessionService) -> APIRouter:
    """Собрать маршруты из переданных сценариев авторизации."""
    router = APIRouter(tags=["auth"])

    @router.post("/auth/telegram/start", status_code=status.HTTP_201_CREATED)
    async def start(response: Response) -> LoginRequest:
        """Создать одноразовую ссылку для входа."""
        response.headers["Cache-Control"] = "no-store"
        return await auth.start()

    @router.post("/auth/telegram/exchange", response_model=TokenResponse, responses={202: {"model": PendingResponse}})
    async def exchange(data: ExchangeRequest, response: Response) -> TokenResponse | JSONResponse:
        """Вернуть JWT после подтверждения ссылки в Telegram."""
        headers = {"Cache-Control": "no-store"}
        state, token = await sessions.exchange(data.token, data.exchange_secret)
        if state == "pending":
            return JSONResponse(PendingResponse().model_dump(), status_code=status.HTTP_202_ACCEPTED, headers=headers)
        if token is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Запрос на вход недоступен", headers=headers)
        response.headers.update(headers)
        return TokenResponse(access_token=token)

    @router.get("/auth/me")
    async def me(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
        response: Response,
    ) -> Account:
        """Вернуть профиль владельца действительного JWT."""
        account = await sessions.current_account(credentials.credentials) if credentials else None
        if account is None:
            raise invalid_session()
        response.headers["Cache-Control"] = "no-store"
        return account

    @router.get("/account/usage", tags=["account"])
    async def usage(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
        response: Response,
    ) -> AccountUsage:
        """Вернуть подписку и использованные ответы владельца JWT."""
        account_usage = await sessions.current_usage(credentials.credentials) if credentials else None
        if account_usage is None:
            raise invalid_session()
        response.headers["Cache-Control"] = "no-store"
        return account_usage

    return router
