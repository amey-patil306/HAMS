from __future__ import annotations

import math
from dataclasses import dataclass
from urllib.parse import urlencode

from flask import current_app, request
from sqlalchemy import func, select

from ..extensions import db


@dataclass
class Page:
    items: list
    page: int
    per_page: int
    total: int

    @property
    def pages(self) -> int:
        return max(1, math.ceil(self.total / self.per_page))

    @property
    def first_index(self) -> int:
        return 0 if self.total == 0 else (self.page - 1) * self.per_page + 1

    @property
    def last_index(self) -> int:
        return min(self.total, self.page * self.per_page)

    def url(self, page: int) -> str:
        args = request.args.to_dict()
        args["page"] = page
        return request.path + "?" + urlencode(args)


def paginate(stmt, *, scalars: bool = True) -> Page:
    per_page = current_app.config["PAGE_SIZE"]
    page = max(1, request.args.get("page", 1, type=int))
    total = db.session.execute(select(func.count()).select_from(stmt.order_by(None).subquery())).scalar_one()
    page = min(page, max(1, math.ceil(total / per_page)))
    res = db.session.execute(stmt.limit(per_page).offset((page - 1) * per_page))
    items = list(res.scalars()) if scalars else list(res)
    return Page(items, page, per_page, total)


def sort_url(key: str) -> str:
    args = request.args.to_dict()
    current = args.get("sort", "")
    args["sort"] = ("-" + key) if current == key else key
    args.pop("page", None)
    return request.path + "?" + urlencode(args)


def int_arg(name: str) -> int | None:
    v = request.args.get(name, "")
    return int(v) if v.isdigit() else None
