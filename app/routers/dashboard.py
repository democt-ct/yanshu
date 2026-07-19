"""仪表盘路由。"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, require_role
from app.models.bookmark import PaperBookmark
from app.models.document import Document
from app.models.note import Note
from app.models.resource import Resource
from app.models.user import User
from app.templating import templates

router = APIRouter(prefix="/dashboard", tags=["dashboard"])


@router.get("/")
async def index(current_user: User = Depends(get_current_user)) -> RedirectResponse:
    """根据角色重定向到对应仪表盘。

    学生未填写研究方向时，优先引导至个人资料页完善信息。
    """
    if current_user.role == "student" and not current_user.research_direction:
        return RedirectResponse(url="/auth/profile?setup=1", status_code=302)
    if current_user.role == "teacher":
        return RedirectResponse(url="/dashboard/teacher", status_code=302)
    return RedirectResponse(url="/dashboard/student", status_code=302)


@router.get("/student", response_class=HTMLResponse)
async def student_dashboard(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("student")),
) -> HTMLResponse:
    """学生仪表盘，展示实际数据概览。"""
    # 方向未填写时兜底跳转（直接访问 /dashboard/student 的场景）
    if not current_user.research_direction:
        return RedirectResponse(url="/auth/profile?setup=1", status_code=302)
    # 文献数量（文献库按方向共享：统计同方向全部非临时文献，并单列本人上传数）
    doc_stmt = (
        select(Document)
        .where(
            Document.research_direction == current_user.research_direction,
            Document.is_temporary.is_(False),
        )
        .order_by(Document.created_at.desc())
    )
    doc_result = await db.execute(doc_stmt)
    documents = list(doc_result.scalars().all())
    doc_count = len(documents)  # 方向内共享文献总数
    completed_docs = sum(1 for d in documents if d.status == "completed")
    my_doc_count = sum(1 for d in documents if d.user_id == current_user.id)  # 本人上传

    # 笔记数量
    note_stmt = select(Note).where(Note.user_id == current_user.id)
    note_result = await db.execute(note_stmt)
    notes = list(note_result.scalars().all())
    note_count = len(notes)

    # 收藏数量
    bm_stmt = select(PaperBookmark).where(PaperBookmark.user_id == current_user.id)
    bm_result = await db.execute(bm_stmt)
    bookmarks = list(bm_result.scalars().all())
    bookmark_count = len(bookmarks)

    # 可用资料数量
    res_stmt = select(Resource).where(
        (Resource.target_students == []) | (Resource.target_students.any(current_user.id))
    )
    res_result = await db.execute(res_stmt)
    resources = list(res_result.scalars().all())
    resource_count = len(resources)

    return templates.TemplateResponse(
        request,
        "dashboard/student.html",
        {
            "user": current_user,
            "doc_count": doc_count,
            "my_doc_count": my_doc_count,
            "completed_docs": completed_docs,
            "note_count": note_count,
            "bookmark_count": bookmark_count,
            "resource_count": resource_count,
            "recent_notes": notes[:5],
            "recent_docs": documents[:5],
        },
    )


@router.get("/teacher", response_class=HTMLResponse)
async def teacher_dashboard(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("teacher")),
) -> HTMLResponse:
    """教师仪表盘，展示实际数据概览。"""
    # 资料数量
    res_stmt = select(Resource).where(Resource.teacher_id == current_user.id)
    res_result = await db.execute(res_stmt)
    resources = list(res_result.scalars().all())
    resource_count = len(resources)

    # 学生数量
    student_stmt = select(User).where(User.role == "student", User.is_active.is_(True))
    student_result = await db.execute(student_stmt)
    students = list(student_result.scalars().all())
    student_count = len(students)

    # 自己的文献
    doc_stmt = select(Document).where(Document.user_id == current_user.id)
    doc_result = await db.execute(doc_stmt)
    documents = list(doc_result.scalars().all())
    doc_count = len(documents)

    return templates.TemplateResponse(
        request,
        "dashboard/teacher.html",
        {
            "user": current_user,
            "resource_count": resource_count,
            "student_count": student_count,
            "doc_count": doc_count,
            "recent_resources": resources[:5],
        },
    )
