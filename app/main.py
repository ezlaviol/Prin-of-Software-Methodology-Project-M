from fastapi import FastAPI, Request, Depends, HTTPException, status, Header, Query
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from sqlalchemy import func, select, and_, text
from uuid import UUID

from . import db, models, auth
from .db import get_db
from .schemas import UserCreate, Token, MessageCreate, FriendshipCreate
from .search_sql import SEARCH, FACETS

app = FastAPI()

templates = Jinja2Templates(directory="templates")
app.mount("/static", StaticFiles(directory="static"), name="static")


def _page_params(page: int, page_size: int):
    return max(page, 1), min(max(page_size, 1), 100)


def _feed_query(db_sess: Session, author_id: UUID | None = None, friends_of: UUID | None = None):
    """messages JOIN users (+ likes count) (+ friendships when friends_of is set)."""
    like_count = (
        select(func.count(models.Like.message_id))
        .where(models.Like.message_id == models.Message.id)
        .correlate(models.Message)
        .scalar_subquery()
    )
    q = (
        db_sess.query(
            models.Message.id,
            models.Message.user_id,
            models.User.email.label("user_email"),
            models.Message.body,
            models.Message.created_at,
            like_count.label("like_count"),
        )
        .join(models.User, models.User.id == models.Message.user_id)
    )
    if author_id is not None:
        q = q.filter(models.Message.user_id == author_id)
    if friends_of is not None:
        q = q.join(
            models.Friendship,
            and_(
                models.Friendship.friend_id == models.Message.user_id,
                models.Friendship.user_id == friends_of,
            ),
        )
    return q


def _paginate(q, page: int, page_size: int):
    page, page_size = _page_params(page, page_size)
    total = q.with_entities(func.count(models.Message.id)).order_by(None).scalar()
    rows = (
        q.order_by(models.Message.created_at.desc(), models.Message.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    items = [dict(r._mapping) for r in rows]
    pages = max((total + page_size - 1) // page_size, 1)
    return {"items": items, "page": page, "page_size": page_size, "total": total, "pages": pages}


def _paginate_all_shards(
    author_id: UUID | None = None,
    friend_ids: set[UUID] | None = None,
    page: int = 1,
    page_size: int = 20,
):
    page, page_size = _page_params(page, page_size)
    if friend_ids is not None and len(friend_ids) == 0:
        return {"items": [], "page": page, "page_size": page_size, "total": 0, "pages": 1}

    sessions = db.get_all_shard_sessions()
    total = 0
    seen_ids = set()
    all_rows = []
    try:
        for s in sessions:
            q = _feed_query(s, author_id=author_id)
            if friend_ids is not None:
                q = q.filter(models.Message.user_id.in_(friend_ids))

            total += q.with_entities(func.count(models.Message.id)).order_by(None).scalar() or 0
            rows = (
                q.order_by(models.Message.created_at.desc(), models.Message.id.desc())
                .limit(page * page_size)
                .all()
            )
            for r in rows:
                d = dict(r._mapping)
                if d["id"] not in seen_ids:
                    seen_ids.add(d["id"])
                    all_rows.append(d)
    finally:
        for s in sessions:
            s.close()

    all_rows.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
    start = (page - 1) * page_size
    pages = max((total + page_size - 1) // page_size, 1)
    return {
        "items": all_rows[start : start + page_size],
        "page": page,
        "page_size": page_size,
        "total": total,
        "pages": pages,
    }


def _find_user_across_shards(target_user_id: UUID):
    """Look up a user on their assigned shard."""
    shard_sess = db.get_shard_session(target_user_id)
    try:
        u = shard_sess.query(models.User).filter(models.User.id == target_user_id).first()
        if u:
            return {
                "id": u.id,
                "email": u.email,
                "hashed_password": u.hashed_password,
                "created_at": u.created_at,
            }
    finally:
        shard_sess.close()
    return None


def _ensure_user_on_shard(shard_sess: Session, target_user_id: UUID):
    """Ensures a shadow User row exists on shard_sess so cross-shard FK constraints succeed."""
    local_user = shard_sess.query(models.User).filter(models.User.id == target_user_id).first()
    if not local_user:
        user_data = _find_user_across_shards(target_user_id)
        if user_data:
            shard_sess.add(
                models.User(
                    id=user_data["id"],
                    email=user_data["email"],
                    hashed_password=user_data["hashed_password"],
                )
            )
            shard_sess.flush()


def _add_friendship_on_user_shard(user_id: UUID, friend_id: UUID):
    """Validates friend across shards and inserts Friendship on user_id's shard safely."""
    if friend_id == user_id:
        raise ValueError("Cannot add yourself as a friend")

    friend_data = _find_user_across_shards(friend_id)
    if not friend_data:
        raise LookupError("User not found")

    user_shard = db.get_shard_session(user_id)
    try:
        _ensure_user_on_shard(user_shard, friend_id)

        existing = (
            user_shard.query(models.Friendship)
            .filter(
                models.Friendship.user_id == user_id,
                models.Friendship.friend_id == friend_id,
            )
            .first()
        )
        if existing:
            raise ValueError("Already friends")

        friendship = models.Friendship(user_id=user_id, friend_id=friend_id)
        user_shard.add(friendship)
        user_shard.commit()
        user_shard.refresh(friendship)
        return friendship
    except Exception:
        user_shard.rollback()
        raise
    finally:
        user_shard.close()

@app.on_event("startup")
def on_startup():
    # Create ORM tables on every shard
    for eng in [db.ENGINES["shard_0"], db.ENGINES["shard_1"]]:
        models.Base.metadata.create_all(bind=eng)

    # Ensure user_directory table exists on the directory database
    with db.ENGINES["directory"].begin() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS user_directory (
                user_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                email TEXT UNIQUE NOT NULL,
                created_at TIMESTAMPTZ DEFAULT now()
            );
        """))

@app.get("/", response_class=HTMLResponse)
def read_root(request: Request):
    return templates.TemplateResponse(request=request, name="index.html")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/register", response_class=HTMLResponse)
def register_form(request: Request):
    return templates.TemplateResponse(request=request, name="register.html")
    # and with error:
    return templates.TemplateResponse(request=request, name="register.html", context={"error": "Email and password required"})
    return templates.TemplateResponse(request=request, name="register.html", context={"error": str(e)})


@app.post("/register")
async def register_form_post(request: Request, db_sess=Depends(get_db)):
    form = await request.form()
    email = form.get("email")
    password = form.get("password")
    if not email or not password:
        return templates.TemplateResponse(request=request, name="register.html", context={"error": "Email and password required"})
    user_in = UserCreate(email=email, password=password)
    try:
        auth.create_user(db_sess, user_in)
    except ValueError as e:
        return templates.TemplateResponse(request=request, name="register.html", context={"error": str(e)})
    token = auth.authenticate_user(db_sess, email, password)
    response = RedirectResponse(url="/feed", status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(key="access_token", value=f"Bearer {token}", httponly=True, samesite="lax")
    return response


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    return templates.TemplateResponse(request=request, name="login.html")


@app.post("/login")
async def login_form_post(request: Request, db_sess=Depends(get_db)):
    form = await request.form()
    email = form.get("email")
    password = form.get("password")
    if not email or not password:
        return templates.TemplateResponse(request=request, name="login.html", context={"error": "Email and password required"})
    token = auth.authenticate_user_for_html(db_sess, email, password)
    if not token:
        return templates.TemplateResponse(request=request, name="login.html", context={"error": "Invalid credentials"})
    response = RedirectResponse(url="/feed", status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(key="access_token", value=f"Bearer {token}", httponly=True, samesite="lax")
    return response


@app.post("/api/register", response_model=dict)
def api_register(user: UserCreate, db_sess=Depends(get_db)):
    try:
        auth.create_user(db_sess, user)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return JSONResponse(status_code=201, content={"msg": "user created"})


@app.post("/api/login", response_model=Token)
def api_login(user: UserCreate, db_sess=Depends(get_db)):
    token = auth.authenticate_user(db_sess, user.email, user.password)
    if not token:
        raise HTTPException(status_code=400, detail="Invalid credentials")
    return {"access_token": token, "token_type": "bearer"}


def get_token_from_request(request: Request = None, authorization: str = Header(None)) -> str:
    if authorization:
        parts = authorization.split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1]
    if request is not None:
        raw = request.cookies.get("access_token")
        if raw:
            return raw[len("Bearer "):] if raw.startswith("Bearer ") else raw
    raise HTTPException(status_code=401, detail="Missing Authorization header")


def get_token_from_header(authorization: str = Header(None)) -> str:
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing Authorization header")
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(status_code=401, detail="Invalid Authorization header")
    return parts[1]


# ============ HTML FEED & FORMS ============

@app.get("/feed", response_class=HTMLResponse)
def feed_page(request: Request, page: int = 1):
    """Feed page (shows all messages across shards)."""
    raw = request.cookies.get("access_token")
    if not raw:
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)
    token = raw[len("Bearer "):] if raw.startswith("Bearer ") else raw
    try:
        current_user_id = auth.get_current_user_id(token)
    except Exception:
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    pg = _paginate_all_shards(page=page, page_size=20)
    result = pg["items"]

    user_shard = db.get_shard_session(current_user_id)
    try:
        friendships = (
            user_shard.query(models.Friendship)
            .filter(models.Friendship.user_id == current_user_id)
            .all()
        )
        friend_ids = {f.friend_id for f in friendships}
    finally:
        user_shard.close()

    friends = []
    for fid in friend_ids:
        f_data = _find_user_across_shards(fid)
        if f_data:
            friends.append({"id": f_data["id"], "email": f_data["email"]})

    page_author_ids = {p["user_id"] for p in result} - {current_user_id}
    discoverable_users = []
    for uid in page_author_ids:
        u_data = _find_user_across_shards(uid)
        if u_data:
            discoverable_users.append(
                {
                    "id": u_data["id"],
                    "email": u_data["email"],
                    "is_friend": u_data["id"] in friend_ids,
                }
            )
    discoverable_users.sort(key=lambda u: u["email"])

    return templates.TemplateResponse(
        request=request,
        name="feed.html",
        context={
            "posts": result,
            "pg": pg,
            "current_user_id": current_user_id,
            "friends": friends,
            "users": discoverable_users,
            "error": request.query_params.get("error"),
            "success": request.query_params.get("success"),
        },
    )


@app.post("/posts")
async def create_post_form(request: Request):
    """Create a post from the web form on the author's shard."""
    raw = request.cookies.get("access_token")
    if not raw:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    token = raw[len("Bearer "):] if raw.startswith("Bearer ") else raw
    try:
        user_id = auth.get_current_user_id(token)
    except Exception:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    form = await request.form()
    body = form.get("body", "").strip()
    if body:
        shard_sess = db.get_shard_session(user_id)
        try:
            db_msg = models.Message(user_id=user_id, body=body)
            shard_sess.add(db_msg)
            shard_sess.commit()
        finally:
            shard_sess.close()
    return RedirectResponse(url="/feed", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/posts/{msg_id}/like")
def like_post_form(msg_id: UUID, request: Request):
    """Like a post from the HTML feed across shards."""
    raw = request.cookies.get("access_token")
    if not raw:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    token = raw[len("Bearer "):] if raw.startswith("Bearer ") else raw
    try:
        user_id = auth.get_current_user_id(token)
    except Exception:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    sessions = db.get_all_shard_sessions()
    try:
        for s in sessions:
            db_msg = s.query(models.Message).filter(models.Message.id == msg_id).first()
            if db_msg:
                existing = (
                    s.query(models.Like)
                    .filter(
                        models.Like.message_id == msg_id,
                        models.Like.user_id == user_id,
                    )
                    .first()
                )
                if existing:
                    return RedirectResponse(
                        url="/feed?error=You+already+liked+this+post",
                        status_code=status.HTTP_303_SEE_OTHER,
                    )
                _ensure_user_on_shard(s, user_id)
                s.add(models.Like(message_id=msg_id, user_id=user_id))
                s.commit()
                return RedirectResponse(
                    url="/feed?success=Post+liked",
                    status_code=status.HTTP_303_SEE_OTHER,
                )
    finally:
        for s in sessions:
            s.close()

    return RedirectResponse(url="/feed?error=Message+not+found", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/posts/{msg_id}/edit", response_class=HTMLResponse)
def edit_post_form_page(msg_id: UUID, request: Request):
    """Show the edit form for a post owner."""
    raw = request.cookies.get("access_token")
    if not raw:
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)
    token = raw[len("Bearer "):] if raw.startswith("Bearer ") else raw
    try:
        user_id = auth.get_current_user_id(token)
    except Exception:
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    shard_sess = db.get_shard_session(user_id)
    try:
        db_msg = shard_sess.query(models.Message).filter(models.Message.id == msg_id).first()
        if not db_msg:
            return RedirectResponse(url="/feed?error=Message+not+found", status_code=status.HTTP_302_FOUND)
        if db_msg.user_id != user_id:
            return RedirectResponse(url="/feed?error=Not+authorized", status_code=status.HTTP_302_FOUND)

        return templates.TemplateResponse(
            request=request,
            name="edit_post.html",
            context={
                "post": {"id": db_msg.id, "body": db_msg.body, "user_id": db_msg.user_id},
                "error": request.query_params.get("error"),
            },
        )
    finally:
        shard_sess.close()


@app.post("/posts/{msg_id}/edit")
async def edit_post_form(msg_id: UUID, request: Request):
    """Update a post from the web form."""
    raw = request.cookies.get("access_token")
    if not raw:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    token = raw[len("Bearer "):] if raw.startswith("Bearer ") else raw
    try:
        user_id = auth.get_current_user_id(token)
    except Exception:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    shard_sess = db.get_shard_session(user_id)
    try:
        db_msg = shard_sess.query(models.Message).filter(models.Message.id == msg_id).first()
        if not db_msg:
            return RedirectResponse(url="/feed?error=Message+not+found", status_code=status.HTTP_303_SEE_OTHER)
        if db_msg.user_id != user_id:
            return RedirectResponse(url="/feed?error=Not+authorized", status_code=status.HTTP_303_SEE_OTHER)

        form = await request.form()
        body = form.get("body", "").strip()
        if not body:
            # and on empty body:
            return templates.TemplateResponse(
                request=request,
                name="edit_post.html",
                context={
                    "post": {"id": db_msg.id, "body": db_msg.body, "user_id": db_msg.user_id},
                    "error": "Post body required",
                },
                status_code=status.HTTP_400_BAD_REQUEST,
            )

        db_msg.body = body
        shard_sess.commit()
        return RedirectResponse(url="/feed?success=Post+updated", status_code=status.HTTP_303_SEE_OTHER)
    finally:
        shard_sess.close()


@app.post("/friends/add")
async def add_friend_form(request: Request):
    """Add a friend from the HTML feed across shards."""
    raw = request.cookies.get("access_token")
    if not raw:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    token = raw[len("Bearer "):] if raw.startswith("Bearer ") else raw
    try:
        user_id = auth.get_current_user_id(token)
    except Exception:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    form = await request.form()
    friend_id_raw = form.get("friend_id")
    try:
        friend_id = UUID(friend_id_raw)
    except (TypeError, ValueError):
        return RedirectResponse(url="/feed?error=Invalid+friend+selection", status_code=status.HTTP_303_SEE_OTHER)

    try:
        _add_friendship_on_user_shard(user_id, friend_id)
    except LookupError:
        return RedirectResponse(url="/feed?error=User+not+found", status_code=status.HTTP_303_SEE_OTHER)
    except ValueError as e:
        msg = str(e).replace(" ", "+")
        return RedirectResponse(url=f"/feed?error={msg}", status_code=status.HTTP_303_SEE_OTHER)

    return RedirectResponse(url="/feed?success=Friend+added", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/logout")
def logout():
    response = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(key="access_token", httponly=True, samesite="lax")
    return response


# ============ JSON MESSAGES API ============

@app.post("/api/messages")
def create_message(
    msg: MessageCreate,
    authorization: str = Header(None),
):
    """Create a new message/post on the author's shard."""
    token = get_token_from_header(authorization)
    user_id = auth.get_current_user_id(token)

    shard_sess = db.get_shard_session(user_id)
    try:
        db_msg = models.Message(user_id=user_id, body=msg.body)
        shard_sess.add(db_msg)
        shard_sess.commit()
        shard_sess.refresh(db_msg)
        return {
            "id": db_msg.id,
            "user_id": db_msg.user_id,
            "body": db_msg.body,
            "created_at": db_msg.created_at,
        }
    finally:
        shard_sess.close()


@app.get("/api/messages")
def list_messages(page: int = Query(1), page_size: int = Query(20)):
    return _paginate_all_shards(page=page, page_size=page_size)


@app.get("/api/messages/{msg_id}")
def get_message(msg_id: UUID):
    sessions = db.get_all_shard_sessions()
    try:
        for s in sessions:
            row = (
                s.query(
                    models.Message.id,
                    models.Message.body,
                    models.Message.created_at,
                    models.User.id.label("user_id"),
                    models.User.email.label("user_email"),
                )
                .join(models.User, models.User.id == models.Message.user_id)
                .filter(models.Message.id == msg_id)
                .first()
            )
            if row:
                return dict(row._mapping)
    finally:
        for s in sessions:
            s.close()
    raise HTTPException(status_code=404, detail="Message not found")


@app.patch("/api/messages/{msg_id}")
def edit_message(
    msg_id: UUID,
    msg: MessageCreate,
    authorization: str = Header(None),
):
    """Edit a message (only owner can edit)."""
    token = get_token_from_header(authorization)
    user_id = auth.get_current_user_id(token)

    shard_sess = db.get_shard_session(user_id)
    try:
        db_msg = shard_sess.query(models.Message).filter(models.Message.id == msg_id).first()
        if not db_msg:
            raise HTTPException(status_code=404, detail="Message not found")
        if db_msg.user_id != user_id:
            raise HTTPException(status_code=403, detail="Not authorized")

        db_msg.body = msg.body
        shard_sess.commit()
        shard_sess.refresh(db_msg)
        return {"id": db_msg.id, "body": db_msg.body, "updated_at": db_msg.updated_at}
    finally:
        shard_sess.close()


@app.post("/api/messages/{msg_id}/like")
def like_message(
    msg_id: UUID,
    authorization: str = Header(None),
):
    """Like a message (stored on the post author's shard)."""
    token = get_token_from_header(authorization)
    user_id = auth.get_current_user_id(token)

    sessions = db.get_all_shard_sessions()
    try:
        for s in sessions:
            db_msg = s.query(models.Message).filter(models.Message.id == msg_id).first()
            if db_msg:
                existing = (
                    s.query(models.Like)
                    .filter(
                        models.Like.message_id == msg_id,
                        models.Like.user_id == user_id,
                    )
                    .first()
                )
                if existing:
                    raise HTTPException(status_code=400, detail="Already liked")

                _ensure_user_on_shard(s, user_id)
                s.add(models.Like(message_id=msg_id, user_id=user_id))
                s.commit()
                return {"msg": "liked"}
    finally:
        for s in sessions:
            s.close()

    raise HTTPException(status_code=404, detail="Message not found")


# ============ JSON FRIENDS & USERS API ============

@app.post("/api/friends")
def add_friend(
    friend_req: FriendshipCreate,
    authorization: str = Header(None),
):
    """Add a friend across shards."""
    token = get_token_from_header(authorization)
    user_id = auth.get_current_user_id(token)
    try:
        friendship = _add_friendship_on_user_shard(user_id, friend_req.user_id)
        return {
            "user_id": friendship.user_id,
            "friend_id": friendship.friend_id,
        }
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/friends")
def list_friends(authorization: str = Header(None)):
    """List friends of the current user."""
    token = get_token_from_header(authorization)
    user_id = auth.get_current_user_id(token)

    user_shard = db.get_shard_session(user_id)
    try:
        friendships = (
            user_shard.query(models.Friendship)
            .filter(models.Friendship.user_id == user_id)
            .all()
        )
        friend_ids = [f.friend_id for f in friendships]
    finally:
        user_shard.close()

    result = []
    for fid in friend_ids:
        friend_data = _find_user_across_shards(fid)
        if friend_data:
            result.append({"id": friend_data["id"], "email": friend_data["email"]})
    return result


@app.get("/api/users")
def list_users(page: int = Query(1), page_size: int = Query(20)):
    page, page_size = _page_params(page, page_size)
    sessions = db.get_all_shard_sessions()
    seen_ids = set()
    all_users = []
    try:
        for s in sessions:
            rows = s.query(models.User.id, models.User.email).all()
            for r in rows:
                if r.id not in seen_ids:
                    seen_ids.add(r.id)
                    all_users.append({"id": r.id, "email": r.email})
    finally:
        for s in sessions:
            s.close()

    all_users.sort(key=lambda u: str(u["id"]))
    total = len(all_users)
    start = (page - 1) * page_size
    return {
        "items": all_users[start : start + page_size],
        "page": page,
        "page_size": page_size,
        "total": total,
    }


@app.get("/api/users/{user_id}")
def get_user(user_id: UUID):
    shard_sess = db.get_shard_session(user_id)
    try:
        u = (
            shard_sess.query(models.User.id, models.User.email, models.User.created_at)
            .filter(models.User.id == user_id)
            .first()
        )
        if not u:
            raise HTTPException(status_code=404, detail="User not found")
        return dict(u._mapping)
    finally:
        shard_sess.close()


@app.get("/api/users/{user_id}/messages")
def list_user_messages(user_id: UUID, page: int = Query(1), page_size: int = Query(20)):
    shard_sess = db.get_shard_session(user_id)
    try:
        return _paginate(_feed_query(shard_sess, author_id=user_id), page, page_size)
    finally:
        shard_sess.close()


@app.get("/api/feed/friends")
def friends_feed(
    page: int = Query(1),
    page_size: int = Query(20),
    authorization: str = Header(None),
):
    user_id = auth.get_current_user_id(get_token_from_header(authorization))
    user_shard = db.get_shard_session(user_id)
    try:
        friendships = (
            user_shard.query(models.Friendship)
            .filter(models.Friendship.user_id == user_id)
            .all()
        )
        friend_ids = {f.friend_id for f in friendships}
    finally:
        user_shard.close()

    return _paginate_all_shards(friend_ids=friend_ids, page=page, page_size=page_size)


@app.get("/api/users/{user_id}/summary")
def user_summary(user_id: UUID):
    shard_sess = db.get_shard_session(user_id)
    try:
        u = shard_sess.query(models.User).filter(models.User.id == user_id).first()
        if not u:
            raise HTTPException(status_code=404, detail="User not found")
        msgs = shard_sess.query(func.count(models.Message.id)).filter(models.Message.user_id == user_id).scalar()
        likes_received = (
            shard_sess.query(func.count(models.Like.message_id))
            .join(models.Message, models.Message.id == models.Like.message_id)
            .filter(models.Message.user_id == user_id)
            .scalar()
        )
        friends = shard_sess.query(func.count(models.Friendship.friend_id)).filter(models.Friendship.user_id == user_id).scalar()
        return {
            "id": u.id,
            "email": u.email,
            "message_count": msgs,
            "likes_received": likes_received,
            "friend_count": friends,
        }
    finally:
        shard_sess.close()


# ========== Search API ===========

@app.get("/api/search")
def search_messages(
    q: str = Query(..., min_length=1, max_length=200),
    author_email: str | None = None,
    min_likes: int | None = Query(None, ge=0),
    page: int = Query(1, ge=1),
):
    page_size = 20
    sessions = db.get_all_shard_sessions()
    seen_ids = set()
    merged_rows = []
    facet_counts: dict[str, int] = {}

    try:
        for s in sessions:
            params = {
                "q": q,
                "author_email": author_email,
                "min_likes": min_likes,
                "lim": page * page_size,
                "off": 0,
            }
            rows = s.execute(SEARCH, params).mappings().all()
            for r in rows:
                d = dict(r)
                row_id = d.get("id")
                if row_id is None or row_id not in seen_ids:
                    if row_id is not None:
                        seen_ids.add(row_id)
                    merged_rows.append(d)

            facets = s.execute(FACETS, {"q": q}).mappings().all()
            for f in facets:
                author = f["author"]
                facet_counts[author] = facet_counts.get(author, 0) + int(f["n"])
    finally:
        for s in sessions:
            s.close()

    if merged_rows and "created_at" in merged_rows[0]:
        merged_rows.sort(key=lambda r: r["created_at"], reverse=True)

    merged_facets = [
        {"author": author, "n": n}
        for author, n in sorted(facet_counts.items(), key=lambda x: x[1], reverse=True)
    ]

    start = (page - 1) * page_size
    page_rows = merged_rows[start : start + page_size]
    total = page_rows[0]["total"] if page_rows and "total" in page_rows[0] else sum(f["n"] for f in merged_facets)

    return {
        "q": q,
        "page": page,
        "page_size": page_size,
        "total": total,
        "results": page_rows,
        "facets": merged_facets,
    }


# ============ HTML UI ============

@app.get("/friends", response_class=HTMLResponse)
def friends_page():
    """Friends are managed from the feed page."""
    return RedirectResponse(url="/feed", status_code=status.HTTP_302_FOUND)
