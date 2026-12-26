from __future__ import annotations

import itertools
import time
from typing import Any, Callable

Action = Callable[..., Any]

_serial = itertools.count()


def button(*, label: str, style: str | None = None, row: int = 0) -> Action:
    def attach(fn: Action) -> Action:
        setattr(fn, "__button__", (label, style, row))
        return fn

    return attach


class View:
    timeout = 180.0

    def bind(self, ctx: Any) -> list[list[dict[str, Any]]]:
        rows: dict[int, list[dict[str, Any]]] = {}
        deadline = time.monotonic() + self.timeout

        def wrap(fn: Action) -> Action:
            async def handle(interaction: Any) -> Any:
                if time.monotonic() > deadline:
                    return await interaction.respond("Expired")
                return await fn(interaction)

            handle.__qualname__ = f"{fn.__qualname__}_{next(_serial)}"
            return handle

        for name in dict.fromkeys(k for cls in type(self).__mro__ for k in vars(cls)):
            if hasattr(getattr(type(self), name, None), "__button__"):
                fn = getattr(self, name)
                label, style, row = fn.__button__
                rows.setdefault(row, []).append(
                    ctx.ui.button(label, wrap(fn), style=style)
                )
        return [rows[key] for key in sorted(rows)]


class Pagination(View):
    def __init__(self, pages: list[str]):
        if not pages:
            raise ValueError("No pages")
        self.pages = pages
        self.index = 0

    @button(label="‹")
    async def previous(self, interaction: Any) -> None:
        self.index = (self.index - 1) % len(self.pages)
        await interaction.edit(self.pages[self.index])

    @button(label="›")
    async def next(self, interaction: Any) -> None:
        self.index = (self.index + 1) % len(self.pages)
        await interaction.edit(self.pages[self.index])


class Confirmation(View):
    def __init__(self, approve: Action, cancel: Action):
        self.approve = approve
        self.cancel = cancel

    @button(label="✓", style="success")
    async def yes(self, interaction: Any) -> Any:
        return await self.approve(interaction)

    @button(label="×", style="danger")
    async def no(self, interaction: Any) -> Any:
        return await self.cancel(interaction)


class Toggle(View):
    def __init__(self, change: Action, value: bool = False):
        self.change, self.value = change, value

    @button(label="◉")
    async def toggle(self, interaction: Any) -> Any:
        self.value = not self.value
        return await self.change(interaction, self.value)


class Progress:
    @staticmethod
    def render(value: int, total: int, width: int = 12) -> str:
        ratio = min(1, max(0, value / total))
        n = round(width * ratio)
        return "●" * n + "○" * (width - n) + f" {ratio:.0%}"
