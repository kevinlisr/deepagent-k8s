"""重置（或创建）管理员密码。

使用场景：
- 修改了 .env 的 ADMIN_PASSWORD，但数据库里的管理员已存在，启动时不会自动覆盖；
- 忘记管理员密码。

用法（必须使用项目 .venv）：
    .venv/Scripts/python.exe scripts/reset_admin_password.py
    .venv/Scripts/python.exe scripts/reset_admin_password.py --username admin

脚本会读取 .env / 环境变量中的数据库配置，交互式输入新密码（不回显）。
"""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

# 允许从任意目录执行：把项目根目录加入 sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import select  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db import Database  # noqa: E402
from app.models import User  # noqa: E402
from app.security import hash_password  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="重置 K8sOps Agent 管理员密码")
    parser.add_argument("--username", help="管理员用户名，默认取 ADMIN_USERNAME")
    parser.add_argument(
        "--password",
        help="新密码；不传则交互式输入（推荐，避免留在命令历史中）",
    )
    args = parser.parse_args()

    settings = get_settings()
    username = args.username or settings.admin_username

    password = args.password
    if not password:
        password = getpass.getpass("新密码: ")
        confirm = getpass.getpass("再次输入: ")
        if password != confirm:
            print("两次输入的密码不一致", file=sys.stderr)
            return 1
    if len(password) < 6:
        print("密码至少需要 6 个字符", file=sys.stderr)
        return 1

    db = Database(settings.sqlalchemy_url)
    # SQLite 的父目录（data/）必须存在，否则会报 unable to open database file
    settings.ensure_dirs()
    db.create_all()
    with db.session() as session:
        user = session.scalar(select(User).where(User.username == username))
        if user is None:
            session.add(
                User(
                    username=username,
                    password_hash=hash_password(password),
                    role="admin",
                    is_active=True,
                )
            )
            action = "已创建管理员"
        else:
            user.password_hash = hash_password(password)
            user.is_active = True
            user.role = "admin"
            action = "已重置管理员密码"
        session.commit()

    print(f"{action}: {username}")
    print("请使用新密码登录；.env 中的 ADMIN_PASSWORD 仅用于首次创建管理员，不会覆盖已有账号。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
