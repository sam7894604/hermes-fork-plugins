"""LINE authorization panel on Telegram: views/actions against the REAL WhitelistStore, plus the adapter's
``lwp:`` callback branch and the ``/line`` command."""
from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.fork_plugins import test_telegram_platform_whitelist_card as card  # installs the telegram mock
from tests.fork_plugins._plugin_loader import load_fork_plugin

_tg_pkg = load_fork_plugin("platforms/telegram")
_tg = _tg_pkg.adapter
panel = _tg.line_panel
RealStore = load_fork_plugin("platforms/line").adapter.WhitelistStore

G = "C" + "a" * 32          # realistic 33-char LINE ids, so the 64-byte callback limit is really exercised
G_ENV = "C" + "e" * 32
G_PEND = "C" + "p" * 32
AMY = "U" + "1" * 32
BOB = "U" + "2" * 32


def _store(line_cfg=None):
    cfg = {"platforms": {"line": line_cfg or {}}}

    def writer(key, value):
        cfg["platforms"]["line"][key] = value

    return RealStore(loader=lambda: cfg, writer=writer)


@pytest.fixture
def store(monkeypatch):
    monkeypatch.delenv("LINE_ALLOWED_GROUPS", raising=False)
    monkeypatch.delenv("LINE_ALLOWED_ROOMS", raising=False)
    s = _store({"admins": ["Uboss"]})
    s.add("group", G, added_by="t", name="家庭群")
    s.record_known_member("group", G, AMY, name="Amy")
    s.record_known_member("group", G, BOB, name="Bob")
    return s


def _buttons(view):
    return [b for row in view.rows for b in row]


def _data(view, label_part):
    hits = [d for label, d in _buttons(view) if label_part in label]
    assert len(hits) == 1, (label_part, _buttons(view))
    return hits[0]


def _tap(store, data):
    return panel.handle(store, data, actor="telegram:1")


class TestViews:
    def test_overview_lists_authorized_env_and_pending(self, store, monkeypatch):
        monkeypatch.setenv("LINE_ALLOWED_GROUPS", G_ENV)
        store.record_attempt(G_PEND, source_type="group", name="新群")
        view = panel.overview(store)
        labels = [label for label, _ in _buttons(view)]
        assert any("家庭群" in lb and "全員" in lb for lb in labels)
        assert any("⏳ 新群" in lb for lb in labels)
        assert sum(1 for lb in labels if lb.startswith("👥")) == 2  # store + env group
        assert "已授權群組／聊天室：2" in view.text and "待核准：1" in view.text

    def test_every_callback_fits_telegram_limit(self, store):
        views = [panel.overview(store), panel.chat_view(store, "group", G)]
        views.append(_tap(store, _data(views[1], "Amy")))  # the confirm screen
        for view in views:
            for _, data in _buttons(view):
                assert len(data.encode()) <= 64, data

    def test_chat_view_shows_mode_and_known_members(self, store):
        view = _tap(store, _data(panel.overview(store), "家庭群"))
        assert "全員可對話" in view.text
        assert {"⬜ Amy", "⬜ Bob"} <= {label for label, _ in _buttons(view)}


class TestActions:
    def test_first_tick_in_open_group_asks_then_restricts(self, store):
        view = panel.chat_view(store, "group", G)
        confirm = _tap(store, _data(view, "Amy"))
        assert store.chat_mode("group", G) == "all", "asking must not change anything"
        assert "只有 Amy 和管理員" in confirm.text
        after = _tap(store, _data(confirm, "確定"))
        assert store.chat_mode("group", G) == "members"
        assert store.chat_members("group", G) == [AMY]
        assert "✅ Amy" in {label for label, _ in _buttons(after)}

    def test_ticks_in_members_mode_apply_immediately(self, store):
        store.add_chat_members("group", G, [AMY])
        view = _tap(store, _data(panel.chat_view(store, "group", G), "Bob"))
        assert store.chat_members("group", G) == [AMY, BOB]
        view = _tap(store, _data(view, "Amy"))
        assert store.chat_members("group", G) == [BOB]
        assert store.chat_mode("group", G) == "members"
        assert view.toast.startswith("已移除")

    def test_members_only_with_empty_list_asks_first(self, store):
        confirm = _tap(store, _data(panel.chat_view(store, "group", G), "只限指定成員"))
        assert store.chat_mode("group", G) == "all"
        assert "只有管理員能對話" in confirm.text
        view = _tap(store, _data(confirm, "確定"))
        assert store.chat_mode("group", G) == "members" and store.chat_members("group", G) == []
        assert "名單是空的" in view.text

    def test_back_to_everyone_keeps_the_list(self, store):
        store.add_chat_members("group", G, [AMY])
        view = _tap(store, _data(panel.chat_view(store, "group", G), "改回全員"))
        assert store.chat_mode("group", G) == "all"
        assert store.chat_members("group", G) == [AMY]
        assert "☑️ Amy" in {label for label, _ in _buttons(view)}

    def test_approve_and_ignore_pending(self, store):
        store.record_attempt(G_PEND, source_type="group", name="新群")
        view = _tap(store, _data(panel.overview(store), "新群"))
        _tap(store, _data(view, "核准"))
        assert store.is_allowed("group", G_PEND) and store.chat_mode("group", G_PEND) == "all"

        other = "C" + "q" * 32
        store.record_attempt(other, source_type="group", name="怪群")
        _tap(store, _data(panel.chat_view(store, "group", other), "忽略"))
        assert not store.is_allowed("group", other)
        assert other not in [p["id"] for p in store.list_pending()]

    def test_stale_pending_buttons_leave_an_approved_group_alone(self, store):
        store.record_attempt(G_PEND, source_type="group", name="新群")
        view = panel.chat_view(store, "group", G_PEND)
        approve, ignore = _data(view, "核准"), _data(view, "忽略")
        store.approve_pending(G_PEND, added_by="dashboard")
        store.add_chat_members("group", G_PEND, [AMY])
        assert "已經在白名單" in _tap(store, ignore).text
        _tap(store, approve)
        assert store.is_allowed("group", G_PEND)
        assert store.chat_mode("group", G_PEND) == "members"  # a re-approve must not reset the mode either
        assert G_PEND not in [p["id"] for p in store.list_pending()]

    def test_revoke_asks_then_removes(self, store):
        confirm = _tap(store, _data(panel.chat_view(store, "group", G), "取消授權"))
        assert store.is_allowed("group", G)
        view = _tap(store, _data(confirm, "確定取消授權"))
        assert not store.is_allowed("group", G)
        assert "已從白名單刪除" in view.text

    def test_overview_trash_asks_then_deletes(self, store):
        store.add_chat_members("group", G, [AMY])
        overview = panel.overview(store)
        row = next(r for r in overview.rows if "家庭群" in r[0][0])
        assert row[1][0] == "🗑"
        confirm = _tap(store, row[1][1])
        assert store.is_allowed("group", G), "asking must not delete"
        assert _data(confirm, "取消") == "lwp:o:0"  # cancel returns to the overview, not the group page
        view = _tap(store, _data(confirm, "確定刪除"))
        assert not store.is_allowed("group", G)
        assert store.chat_mode("group", G) == "all" and store.chat_members("group", G) == []
        assert not any("家庭群" in label for label, _ in _buttons(view))

    def test_overview_trash_on_pending_ignores_it(self, store):
        store.record_attempt(G_PEND, source_type="group", name="新群")
        row = next(r for r in panel.overview(store).rows if "新群" in r[0][0])
        _tap(store, _data(_tap(store, row[1][1]), "確定忽略"))
        assert G_PEND not in [p["id"] for p in store.list_pending()]
        assert not store.is_allowed("group", G_PEND)

    def test_env_group_has_no_trash(self, store, monkeypatch):
        monkeypatch.setenv("LINE_ALLOWED_GROUPS", G_ENV)
        row = next(r for r in panel.overview(store).rows if r[0][1] == f"lwp:v:g:{G_ENV}:0")
        assert len(row) == 1
        view = _tap(store, f"lwp:d:g:{G_ENV}")  # a forged 🗑 is refused
        assert "環境變數" in view.text and G_ENV in os.environ["LINE_ALLOWED_GROUPS"]

    def test_every_screen_can_be_closed(self, store):
        store.record_attempt(G_PEND, source_type="group", name="新群")
        for view in (panel.overview(store), panel.chat_view(store, "group", G),
                     panel.chat_view(store, "group", G_PEND)):
            assert panel.CLOSE in [d for _, d in _buttons(view)]

    def test_env_group_cannot_be_revoked_here(self, store, monkeypatch):
        monkeypatch.setenv("LINE_ALLOWED_GROUPS", G_ENV)
        view = panel.chat_view(store, "group", G_ENV)
        assert "環境變數授權" in view.text
        assert not any("取消授權" in label for label, _ in _buttons(view))
        _tap(store, f"lwp:X:g:{G_ENV}")  # a forged confirm is refused too
        assert G_ENV in os.environ["LINE_ALLOWED_GROUPS"]

    def test_stale_member_button_changes_nothing(self, store):
        store.add_chat_members("group", G, [AMY])
        data = _data(panel.chat_view(store, "group", G), "Bob")
        store.forget_known_member("group", G, BOB)
        view = _tap(store, data)
        assert store.chat_members("group", G) == [AMY]
        assert "清單已變更" in view.text

    def test_actions_on_a_revoked_group_are_refused(self, store):
        data = _data(panel.chat_view(store, "group", G), "只限指定成員")
        store.remove("group", G)
        _tap(store, f"lwp:M:g:{G}")
        _tap(store, data)
        assert store.chat_mode("group", G) == "all"

    def test_member_pages_keep_their_page(self, store):
        store.add_chat_members("group", G, [AMY])
        for i in range(10):
            store.record_known_member("group", G, f"U{i:02d}" + "f" * 30, name=f"人{i:02d}")
        page0 = panel.chat_view(store, "group", G)
        page1 = _tap(store, _data(page0, "下一頁"))
        target = next(label for label, _ in _buttons(page1) if label.startswith("⬜"))
        view = _tap(store, _data(page1, target))
        assert "2/2" in {label for label, _ in _buttons(view)}

    def test_garbage_data_falls_back_to_overview(self, store):
        assert "LINE 授權面板" in _tap(store, "lwp:zz").text
        assert "LINE 授權面板" in _tap(store, "lwp:t:g").text


@pytest.mark.asyncio
class TestTelegramGlue:
    async def _run(self, store, data, user_id="999"):
        adapter = card._make_adapter()
        update, query = card._make_query(data, user_id=user_id)
        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False), \
                patch.object(_tg, "_whitelist_store_class", return_value=lambda: store):
            await adapter._handle_callback_query(update, MagicMock())
        return query

    async def test_admin_tap_redraws_card(self, store):
        store.set_card_admins("telegram", ["999"])
        query = await self._run(store, f"lwp:v:g:{G}:0")
        query.edit_message_text.assert_awaited_once()
        assert "家庭群" in query.edit_message_text.await_args.kwargs["text"]

    async def test_non_admin_tap_changes_nothing(self, store):
        query = await self._run(store, f"lwp:M:g:{G}", user_id="12345")
        assert store.chat_mode("group", G) == "all"
        query.edit_message_text.assert_not_called()

    async def test_card_button_posts_a_new_panel_and_keeps_the_card(self, store):
        store.set_card_admins("telegram", ["999"])
        adapter = card._make_adapter()
        adapter.send_line_panel = AsyncMock(return_value=SimpleNamespace(success=True))
        update, query = card._make_query(panel.OPEN_NEW)
        query.message.message_thread_id = None
        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False), \
                patch.object(_tg, "_whitelist_store_class", return_value=lambda: store):
            await adapter._handle_callback_query(update, MagicMock())
        adapter.send_line_panel.assert_awaited_once_with("555", None)
        query.edit_message_text.assert_not_called()  # the Approve/Ignore card must survive

    async def test_card_button_needs_an_admin(self, store):
        adapter = card._make_adapter()
        adapter.send_line_panel = AsyncMock()
        update, query = card._make_query(panel.OPEN_NEW, user_id="12345")
        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False), \
                patch.object(_tg, "_whitelist_store_class", return_value=lambda: store):
            await adapter._handle_callback_query(update, MagicMock())
        adapter.send_line_panel.assert_not_called()

    async def test_close_deletes_the_card(self, store):
        adapter = card._make_adapter()
        update, query = card._make_query(panel.CLOSE, user_id="12345")  # closing needs no whitelist admin
        query.message.delete = AsyncMock()
        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False), \
                patch.object(_tg, "_whitelist_store_class", return_value=lambda: store):
            await adapter._handle_callback_query(update, MagicMock())
        query.message.delete.assert_awaited_once()
        query.edit_message_text.assert_not_called()

    async def test_close_collapses_when_delete_is_refused(self, store):
        adapter = card._make_adapter()
        update, query = card._make_query(panel.CLOSE)
        query.message.delete = AsyncMock(side_effect=Exception("message can't be deleted"))
        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False), \
                patch.object(_tg, "_whitelist_store_class", side_effect=ImportError("store down")):
            await adapter._handle_callback_query(update, MagicMock())
        query.edit_message_text.assert_awaited_once()
        assert query.edit_message_text.await_args.kwargs["reply_markup"] is None

    async def test_store_unavailable_fails_closed(self):
        adapter = card._make_adapter()
        update, query = card._make_query(f"lwp:M:g:{G}")
        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False), \
                patch.object(_tg, "_whitelist_store_class", side_effect=ImportError("no line plugin")):
            await adapter._handle_callback_query(update, MagicMock())
        query.answer.assert_awaited_once()
        query.edit_message_text.assert_not_called()

    async def test_line_command(self, store):
        store.set_card_admins("telegram", ["999"])
        adapter = card._make_adapter()
        adapter.send_line_panel = AsyncMock(return_value=SimpleNamespace(success=True))
        tg_source = SimpleNamespace(platform=SimpleNamespace(value="telegram"), user_id="999", chat_id="555",
                                    thread_id=None)
        with patch.object(_tg, "_whitelist_store_class", return_value=lambda: store), \
                patch.object(_tg, "_telegram_adapter", return_value=adapter):
            assert await _tg._line_command("", source=tg_source) is None
            adapter.send_line_panel.assert_awaited_once_with("555", None)
            stranger = SimpleNamespace(**{**vars(tg_source), "user_id": "1"})
            assert "不是白名單管理員" in await _tg._line_command("", source=stranger)
            line_src = SimpleNamespace(**{**vars(tg_source), "platform": SimpleNamespace(value="line")})
            assert "Telegram" in await _tg._line_command("", source=line_src)
            assert "📋" in await _tg._line_command("")  # a core that passes no source
        assert adapter.send_line_panel.await_count == 1

    async def test_send_line_panel_posts_overview(self, store):
        adapter = card._make_adapter()
        adapter._send_message_with_thread_fallback = AsyncMock(return_value=SimpleNamespace(message_id=3))
        with patch.object(_tg, "_whitelist_store_class", return_value=lambda: store):
            res = await adapter.send_line_panel("555")
        assert res.success
        assert "LINE 授權面板" in adapter._send_message_with_thread_fallback.await_args.kwargs["text"]


def test_register_adds_line_command():
    seen = {}

    class Ctx:
        def register_platform(self, **kwargs):
            seen["platform"] = kwargs

        def register_command(self, name, handler, description=""):
            seen["command"] = (name, handler)

        def __getattr__(self, name):
            return lambda *a, **k: None

    _tg.register(Ctx())
    assert seen["command"] == ("line", _tg._line_command)


def test_line_is_not_a_builtin_command():
    from hermes_cli.commands import resolve_command
    assert resolve_command("line") is None  # PluginContext.register_command would skip a clash


@pytest.mark.asyncio
async def test_gateway_dispatch_passes_the_chat_source(store):
    """The core's call boundary must hand ``source`` to the handler, or /line cannot tell who asked."""
    from hermes_cli.plugin_command_dispatch import invoke_plugin_command
    store.set_card_admins("telegram", ["999"])
    adapter = card._make_adapter()
    adapter.send_line_panel = AsyncMock(return_value=SimpleNamespace(success=True))
    src = SimpleNamespace(platform=SimpleNamespace(value="telegram"), user_id="999", chat_id="555", thread_id="7")
    with patch.object(_tg, "_whitelist_store_class", return_value=lambda: store), \
            patch.object(_tg, "_telegram_adapter", return_value=adapter):
        result = await invoke_plugin_command(_tg._line_command, "", source=src, session_id="", session_key="",
                                             platform="telegram")
    assert result is None
    adapter.send_line_panel.assert_awaited_once_with("555", {"thread_id": "7"})
