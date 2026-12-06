"""Изолированный модуль набора в гильдию World of Warcraft ENEMY.

Для отключения модуля достаточно убрать импорт/инициализацию и listeners
в основном файле бота, а этот файл и wow_applications.json можно удалить.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import discord


# ============================== КОНФИГУРАЦИЯ ==============================

WOW_ACCESS_ROLE_ID = 1557399397753557033       # World of Warcraft
WOW_GUILD_ROLE_ID = 1557399393890730034        # WoW гильдия (рекрут)
WOW_RAIDER_ROLE_ID = 1557399390455599154       # WoW рейдер
WOW_OFFICER_ROLE_ID = 1557399387150483626      # WoW офицер

WOW_RECRUITMENT_CHANNEL_ID = 1576984769991024710
WOW_STATIC_RECRUITMENT_CHANNEL_ID = 1578100672484614204
WOW_STATIC_CONTACT_USER_ID = 328581459998801920
WOW_APPLICATIONS_CHANNEL_ID = 1576984083710484631
WOW_SELF_ASSIGN_CHANNEL_ID = 1447222045539827876

WOW_ROLE_IDS = {
    WOW_ACCESS_ROLE_ID,
    WOW_GUILD_ROLE_ID,
    WOW_RAIDER_ROLE_ID,
    WOW_OFFICER_ROLE_ID,
}

# Базовая роль World of Warcraft — доступ к направлению, а не членство в гильдии.
# Даже после отклонения заявки или исключения игрок сохраняет её и может получить её снова.
# Повторная подача запрещается только после исключения; отклонённую заявку можно исправить и отправить заново.
WOW_MEMBER_ROLE_IDS = WOW_ROLE_IDS - {WOW_ACCESS_ROLE_ID}

WOW_RECRUITMENT_TEXT = (
    "## 🧌  Гильдия ENEMY — набор открыт!\n"
    "Ищем игроков, готовых вместе покорять Азерот и развивать наше сообщество.\n\n"
    "**Наши планы и интересы:**\n"
    "* освоение актуального игрового контента;\n"
    "* совместные рейды и подготовка статика;\n"
    "* PvP и другие активности по интересам участников.\n\n"
    "Нас уже **160+**, и мы рады игрокам **любых классов и уровней**.\n\n"
    "**Как присоединиться?**\n"
    "Заходите в Discord гильдии и выбирайте игровые роли. Кнопка «Подать заявку в гильдию» "
    "отправляет заявку на вступление в гильдию. Для подачи заявки в статик используйте "
    f"отдельное сообщение в канале <#{WOW_STATIC_RECRUITMENT_CHANNEL_ID}>. "
    "Набор в первую очередь будет проходить "
    "среди игроков, которые находятся в нашем Discord — так проще общаться, "
    "договариваться и готовиться к совместной игре.\n\n"
    "**Всем мира, добра и удачных приключений в Азероте!**"
)

LOGGER = logging.getLogger("enemy_bot.wow")


class WorldOfWarcraftModule:
    """Независимый WoW-модуль: публикация набора, заявки, решения и роли."""

    def __init__(self, bot: discord.Client, base_dir: str | os.PathLike[str]):
        self.bot = bot
        self.data_path = Path(base_dir) / "wow_applications.json"
        self._state_lock = asyncio.Lock()
        self._initialized = False
        self._views_registered = False
        self._silent_role_notifications: set[tuple[int, int]] = set()
        self._application_action_locks: dict[str, asyncio.Lock] = {}
        self.state: dict[str, Any] = {
            "recruitment_message_id": None,
            "static_recruitment_message_id": None,
            "applications": {},
            "blocked_users": {},
        }

    # ------------------------------ ХРАНИЛИЩЕ ------------------------------

    def _load_state_sync(self) -> dict[str, Any]:
        if not self.data_path.exists():
            return {
                "recruitment_message_id": None,
                "static_recruitment_message_id": None,
                "applications": {},
                "blocked_users": {},
                "original_nicknames": {},
            }
        try:
            with self.data_path.open("r", encoding="utf-8") as file:
                loaded = json.load(file)
            if not isinstance(loaded, dict):
                raise ValueError("корень JSON должен быть объектом")
            loaded.setdefault("recruitment_message_id", None)
            loaded.setdefault("static_recruitment_message_id", None)
            loaded.setdefault("applications", {})
            loaded.setdefault("blocked_users", {})
            loaded.setdefault("original_nicknames", {})
            return loaded
        except Exception:
            LOGGER.exception("Не удалось прочитать %s; использую пустое состояние", self.data_path)
            return {
                "recruitment_message_id": None,
                "static_recruitment_message_id": None,
                "applications": {},
                "blocked_users": {},
                "original_nicknames": {},
            }

    def _save_state_sync(self) -> None:
        self.data_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix="wow_applications_",
            suffix=".tmp",
            dir=str(self.data_path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(self.state, file, ensure_ascii=False, indent=2)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_name, self.data_path)
        finally:
            try:
                if os.path.exists(temp_name):
                    os.remove(temp_name)
            except OSError:
                pass

    def is_user_blocked(self, user_id: int) -> bool:
        """Блокирует повторное вступление только после исключения, но не после отклонения заявки."""
        block = self.state.get("blocked_users", {}).get(str(user_id))
        # В старых сохранениях отклонённые заявки тоже попадали в blocked_users.
        # Такие записи больше не считаются блокировкой: повторная подача разрешена.
        return isinstance(block, dict) and block.get("status") == "excluded"

    def _find_active_application(self, user_id: int) -> dict[str, Any] | None:
        candidates = [
            app for app in self.state.get("applications", {}).values()
            if int(app.get("user_id", 0)) == int(user_id) and app.get("status") == "accepted"
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda app: app.get("submitted_at", ""))

    # ------------------------------ ИНИЦИАЛИЗАЦИЯ ------------------------------

    async def initialize(self) -> None:
        """Загружает данные, регистрирует persistent views и обновляет пост набора."""
        if self._initialized:
            return

        async with self._state_lock:
            self.state = self._load_state_sync()

        if not self._views_registered:
            self.bot.add_view(RecruitmentLayoutView(self))
            self.bot.add_view(StaticRecruitmentLayoutView(self))

            # Восстанавливаем кнопки на ранее отправленных заявках после перезапуска.
            for app_id, app in self.state.get("applications", {}).items():
                status = app.get("status")
                if status in {"pending", "accepted"}:
                    self.bot.add_view(
                        ApplicationMessageView(self, app_id),
                        message_id=app.get("message_id"),
                    )
            self._views_registered = True

        # Сверяем уже существующих участников после загрузки кэша: это поддерживает
        # корректные клантеги и блокировки после перезапуска, даже если роль
        # поменялась, пока бот был выключен.
        await self.sync_existing_members()

        # При недоступности канала оставляем модуль неинициализированным: повторный
        # on_ready попробует ещё раз, но persistent views второй раз не регистрируются.
        await self.ensure_recruitment_message()
        await self.ensure_static_recruitment_message()
        self._initialized = True
        LOGGER.info("Модуль World of Warcraft инициализирован")

    async def ensure_recruitment_message(self) -> None:
        channel = self.bot.get_channel(WOW_RECRUITMENT_CHANNEL_ID)
        if channel is None:
            channel = await self.bot.fetch_channel(WOW_RECRUITMENT_CHANNEL_ID)

        message = None
        saved_message_id = self.state.get("recruitment_message_id")
        if saved_message_id:
            try:
                message = await channel.fetch_message(int(saved_message_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                message = None

        if message is None and hasattr(channel, "history"):
            async for candidate in channel.history(limit=100):
                if candidate.author.id != self.bot.user.id:
                    continue
                if self._message_has_custom_id(candidate, "wow_recruitment_apply"):
                    message = candidate
                    break

        view = RecruitmentLayoutView(self)
        if message is None:
            message = await channel.send(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await message.edit(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        async with self._state_lock:
            self.state["recruitment_message_id"] = message.id
            self._save_state_sync()

    async def ensure_static_recruitment_message(self) -> None:
        channel = self.bot.get_channel(WOW_STATIC_RECRUITMENT_CHANNEL_ID)
        if channel is None:
            channel = await self.bot.fetch_channel(WOW_STATIC_RECRUITMENT_CHANNEL_ID)

        message = None
        saved_message_id = self.state.get("static_recruitment_message_id")
        if saved_message_id:
            try:
                message = await channel.fetch_message(int(saved_message_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                message = None

        if message is None and hasattr(channel, "history"):
            async for candidate in channel.history(limit=100):
                if candidate.author.id != self.bot.user.id:
                    continue
                if self._message_has_custom_id(candidate, "wow_static_apply"):
                    message = candidate
                    break

        view = StaticRecruitmentLayoutView(self)
        allowed_mentions = discord.AllowedMentions(
            everyone=False,
            users=[discord.Object(id=WOW_STATIC_CONTACT_USER_ID)],
            roles=False,
            replied_user=False,
        )
        if message is None:
            message = await channel.send(view=view, allowed_mentions=allowed_mentions)
        else:
            await message.edit(view=view, allowed_mentions=allowed_mentions)

        async with self._state_lock:
            self.state["static_recruitment_message_id"] = message.id
            self._save_state_sync()

    async def sync_existing_members(self) -> None:
        for guild in self.bot.guilds:
            for member in guild.members:
                if member.bot:
                    continue
                member_wow_roles = {role.id for role in member.roles} & WOW_ROLE_IDS
                if not member_wow_roles:
                    continue
                # Блокировка касается только членских ролей. Базовая роль
                # World of Warcraft никогда не снимается и не блокируется.
                if self.is_user_blocked(member.id) and member_wow_roles & WOW_MEMBER_ROLE_IDS:
                    await self._remove_all_wow_roles(
                        member,
                        "Синхронизация WoW: запрет членских ролей после исключения",
                    )
                    continue
                if WOW_GUILD_ROLE_ID in member_wow_roles:
                    await self._sync_existing_wow_nickname(member)

    @staticmethod
    def _message_has_custom_id(message: discord.Message, custom_id: str) -> bool:
        pending = list(getattr(message, "components", ()) or ())
        while pending:
            component = pending.pop()
            if getattr(component, "custom_id", None) == custom_id:
                return True
            pending.extend(getattr(component, "children", ()) or ())
        return False

    # ------------------------------ ЗАЯВКИ ------------------------------

    async def open_application_modal(self, interaction: discord.Interaction) -> None:
        member = interaction.user
        if self.is_user_blocked(member.id):
            await interaction.response.send_message(
                "⛔ После исключения из гильдии ENEMY повторная подача заявки в World of Warcraft недоступна.",
                ephemeral=True,
            )
            return

        if not isinstance(member, discord.Member) or not any(
            role.id == WOW_ACCESS_ROLE_ID for role in member.roles
        ):
            await interaction.response.send_message(
                "Для подачи заявки сначала выберите роль **World of Warcraft** "
                f"в [канале «О нас»](https://discord.com/channels/{interaction.guild_id}/{WOW_SELF_ASSIGN_CHANNEL_ID}).",
                ephemeral=True,
            )
            return

        existing = self._get_user_pending_or_accepted_application(member.id)
        if existing:
            app_id, app = existing
            status_text = "уже находится на рассмотрении" if app.get("status") == "pending" else "уже одобрена"
            await interaction.response.send_message(
                f"У вас есть заявка, которая {status_text}. Повторная отправка сейчас недоступна.",
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(WoWApplicationModal(self))

    def _get_user_pending_or_accepted_application(
        self,
        user_id: int,
        application_type: str = "guild",
    ):
        for app_id, app in self.state.get("applications", {}).items():
            stored_type = app.get("application_type", "guild")
            if (
                int(app.get("user_id", 0)) == int(user_id)
                and stored_type == application_type
                and app.get("status") in {"pending", "accepted"}
            ):
                return app_id, app
        return None

    async def submit_application(
        self,
        interaction: discord.Interaction,
        game_nickname: str,
        class_spec: str,
        professions: str,
        experience: str,
    ) -> None:
        member = interaction.user
        if not isinstance(member, discord.Member):
            await interaction.response.send_message("Форму можно отправить только на сервере.", ephemeral=True)
            return
        if self.is_user_blocked(member.id):
            await interaction.response.send_message(
                "⛔ После исключения повторная подача заявки недоступна.", ephemeral=True
            )
            return
        if not any(role.id == WOW_ACCESS_ROLE_ID for role in member.roles):
            await interaction.response.send_message(
                "Для подачи заявки необходима роль **World of Warcraft**.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        async with self._state_lock:
            existing = self._get_user_pending_or_accepted_application(member.id)
            if existing:
                await interaction.followup.send(
                    "У вас уже есть активная заявка. Дождитесь решения офицеров.", ephemeral=True
                )
                return

            app_id = uuid.uuid4().hex[:12]
            submitted_at = datetime.now(timezone.utc).isoformat()
            app = {
                "application_type": "guild",
                "user_id": member.id,
                "guild_id": member.guild.id,
                "game_nickname": game_nickname.strip(),
                "class_spec": class_spec.strip(),
                "professions": professions.strip(),
                "experience": experience.strip(),
                "submitted_at": submitted_at,
                "status": "pending",
                "submitted_by_tag": str(member),
            }
            self.state.setdefault("applications", {})[app_id] = app
            self._save_state_sync()

        try:
            channel = self.bot.get_channel(WOW_APPLICATIONS_CHANNEL_ID)
            if channel is None:
                channel = await self.bot.fetch_channel(WOW_APPLICATIONS_CHANNEL_ID)
            self._check_officer_ping_permissions(channel)
            message = await channel.send(
                view=ApplicationMessageView(self, app_id),
                # TextDisplay с <@&...> поддерживает пинги; разрешена только
                # роль WoW офицер, все остальные упоминания запрещены.
                allowed_mentions=self._officer_allowed_mentions(),
            )
        except Exception as exc:
            LOGGER.exception("Не удалось отправить заявку WoW в админский канал")
            async with self._state_lock:
                self.state.get("applications", {}).pop(app_id, None)
                self._save_state_sync()
            await interaction.followup.send(
                f"Не удалось доставить заявку офицерам. Попробуйте позже. ({type(exc).__name__})",
                ephemeral=True,
            )
            return

        async with self._state_lock:
            self.state["applications"][app_id]["message_id"] = message.id
            self.state["applications"][app_id]["admin_channel_id"] = WOW_APPLICATIONS_CHANNEL_ID
            self._save_state_sync()

        # Persistent view уже зарегистрирован отправкой сообщения; при следующем
        # запуске его повторно зарегистрирует initialize() по сохранённому message_id.
        await interaction.followup.send(
            "✅ Заявка отправлена! Офицеры гильдии рассмотрят её и сообщат вам о решении в личных сообщениях.",
            ephemeral=True,
        )

    async def open_static_application_modal(self, interaction: discord.Interaction) -> None:
        member = interaction.user
        if not isinstance(member, discord.Member):
            await interaction.response.send_message("Форму можно отправить только на сервере.", ephemeral=True)
            return
        if self.is_user_blocked(member.id):
            await interaction.response.send_message(
                "⛔ После исключения повторная подача заявки недоступна.", ephemeral=True
            )
            return
        if not any(role.id == WOW_GUILD_ROLE_ID for role in member.roles):
            await interaction.response.send_message(
                "Заявку в статик могут подавать только участники с ролью **WoW гильдия**.",
                ephemeral=True,
            )
            return
        if any(role.id == WOW_RAIDER_ROLE_ID for role in member.roles):
            await interaction.response.send_message(
                "У вас уже есть роль **WoW рейдер**.", ephemeral=True
            )
            return
        existing = self._get_user_pending_or_accepted_application(member.id, "static")
        if existing:
            _, app = existing
            status_text = "находится на рассмотрении" if app.get("status") == "pending" else "уже одобрена"
            await interaction.response.send_message(
                f"Ваша заявка в статик {status_text}. Повторная отправка сейчас недоступна.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(WoWStaticApplicationModal(self))

    async def submit_static_application(
        self,
        interaction: discord.Interaction,
        game_nickname: str,
        class_spec: str,
        raid_experience: str,
        availability: str,
        raid_lead_experience: str,
    ) -> None:
        member = interaction.user
        if not isinstance(member, discord.Member):
            await interaction.response.send_message("Форму можно отправить только на сервере.", ephemeral=True)
            return
        if self.is_user_blocked(member.id):
            await interaction.response.send_message(
                "⛔ После исключения повторная подача заявки недоступна.", ephemeral=True
            )
            return
        if not any(role.id == WOW_GUILD_ROLE_ID for role in member.roles):
            await interaction.response.send_message(
                "Для подачи заявки в статик необходима роль **WoW гильдия**.", ephemeral=True
            )
            return
        if any(role.id == WOW_RAIDER_ROLE_ID for role in member.roles):
            await interaction.response.send_message(
                "У вас уже есть роль **WoW рейдер**.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self._state_lock:
            existing = self._get_user_pending_or_accepted_application(member.id, "static")
            if existing:
                await interaction.followup.send(
                    "У вас уже есть активная заявка в статик. Дождитесь решения офицеров.",
                    ephemeral=True,
                )
                return
            app_id = uuid.uuid4().hex[:12]
            self.state.setdefault("applications", {})[app_id] = {
                "application_type": "static",
                "user_id": member.id,
                "guild_id": member.guild.id,
                "game_nickname": game_nickname.strip(),
                "class_spec": class_spec.strip(),
                "raid_experience": raid_experience.strip(),
                "availability": availability.strip(),
                "raid_lead_experience": raid_lead_experience.strip(),
                "submitted_at": datetime.now(timezone.utc).isoformat(),
                "status": "pending",
                "submitted_by_tag": str(member),
            }
            self._save_state_sync()

        try:
            channel = self.bot.get_channel(WOW_APPLICATIONS_CHANNEL_ID)
            if channel is None:
                channel = await self.bot.fetch_channel(WOW_APPLICATIONS_CHANNEL_ID)
            self._check_officer_ping_permissions(channel)
            message = await channel.send(
                view=ApplicationMessageView(self, app_id),
                allowed_mentions=self._officer_allowed_mentions(),
            )
        except Exception as exc:
            LOGGER.exception("Не удалось отправить заявку в статик в админский канал")
            async with self._state_lock:
                self.state.get("applications", {}).pop(app_id, None)
                self._save_state_sync()
            await interaction.followup.send(
                f"Не удалось доставить заявку офицерам. Попробуйте позже. ({type(exc).__name__})",
                ephemeral=True,
            )
            return

        async with self._state_lock:
            self.state["applications"][app_id]["message_id"] = message.id
            self.state["applications"][app_id]["admin_channel_id"] = WOW_APPLICATIONS_CHANNEL_ID
            self._save_state_sync()

        await interaction.followup.send(
            "✅ Заявка в статик отправлена! Офицеры рассмотрят её и сообщат вам о решении в личных сообщениях.",
            ephemeral=True,
        )

    async def _handle_static_application_action_locked(
        self,
        interaction: discord.Interaction,
        app_id: str,
        action: str,
    ) -> None:
        reviewer = interaction.user
        if not isinstance(reviewer, discord.Member) or not any(
            role.id == WOW_OFFICER_ROLE_ID for role in reviewer.roles
        ):
            await interaction.response.send_message(
                "⛔ Рассматривать заявки могут только пользователи с ролью **WoW офицер**.",
                ephemeral=True,
            )
            return

        app = self.state.get("applications", {}).get(app_id)
        if not app or app.get("application_type") != "static":
            await interaction.response.send_message("Заявка в статик не найдена.", ephemeral=True)
            return
        expected_status = "pending" if action in {"accept", "reject"} else "accepted"
        if action not in {"accept", "reject", "exclude"} or app.get("status") != expected_status:
            await interaction.response.send_message(
                "Эта заявка уже обработана или действие больше недоступно.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        target = await self._fetch_member(
            int(app.get("guild_id", interaction.guild_id)), int(app["user_id"])
        )

        if action == "accept":
            if target is None:
                await interaction.followup.send(
                    "Пользователь уже отсутствует на сервере. Выдать роль WoW рейдер сейчас невозможно.",
                    ephemeral=True,
                )
                return
            if not any(role.id == WOW_GUILD_ROLE_ID for role in target.roles):
                await interaction.followup.send(
                    "У пользователя больше нет роли **WoW гильдия**. Сначала необходимо восстановить членство в гильдии.",
                    ephemeral=True,
                )
                return
            raider_role = target.guild.get_role(WOW_RAIDER_ROLE_ID)
            if raider_role is None:
                await interaction.followup.send(
                    f"Не найдена роль WoW рейдер (`{WOW_RAIDER_ROLE_ID}`). Проверьте ID роли.",
                    ephemeral=True,
                )
                return
            try:
                if raider_role not in target.roles:
                    self._silent_role_notifications.add((target.id, WOW_RAIDER_ROLE_ID))
                    await target.add_roles(
                        raider_role,
                        reason=f"Принятие в WoW статик: офицер {reviewer.id}",
                    )
            except Exception as exc:
                self._silent_role_notifications.discard((target.id, WOW_RAIDER_ROLE_ID))
                LOGGER.exception("Не удалось выдать роль WoW рейдер пользователю %s", target.id)
                await interaction.followup.send(
                    f"Не удалось выдать роль WoW рейдер: {exc}", ephemeral=True
                )
                return

            async with self._state_lock:
                stored_app = self.state["applications"][app_id]
                stored_app["status"] = "accepted"
                stored_app["reviewed_at"] = datetime.now(timezone.utc).isoformat()
                stored_app["reviewed_by"] = reviewer.id
                self._save_state_sync()

            await self._sync_existing_wow_nickname(target)
            await self._send_dm(
                target,
                "✅ **Ваша заявка в статик ENEMY одобрена!**\n\n"
                "Вам дополнительно выдана роль **WoW рейдер**. Роль **WoW гильдия** сохранена.",
            )
            await self._refresh_application_message(interaction, app_id)
            await interaction.followup.send(
                "✅ Игрок принят в статик: роль **WoW рейдер** выдана дополнительно к роли **WoW гильдия**.",
                ephemeral=True,
            )
            return

        if action == "reject":
            async with self._state_lock:
                stored_app = self.state["applications"][app_id]
                stored_app["status"] = "rejected"
                stored_app["reviewed_at"] = datetime.now(timezone.utc).isoformat()
                stored_app["reviewed_by"] = reviewer.id
                self._save_state_sync()
            if target is not None:
                await self._send_dm(
                    target,
                    "ℹ️ **Ваша заявка в статик ENEMY не одобрена.**\n\n"
                    "Роль **WoW гильдия** остаётся у вас, роль **WoW рейдер** не выдавалась. "
                    "Вы можете исправить анкету и подать её повторно в канале набора в статик: "
                    f"https://discord.com/channels/{target.guild.id}/{WOW_STATIC_RECRUITMENT_CHANNEL_ID}",
                )
            await self._refresh_application_message(interaction, app_id)
            await interaction.followup.send(
                "❌ Заявка в статик не одобрена. Игрок может исправить анкету и подать её повторно. "
                "Роль **WoW гильдия** не затронута, роль **WoW рейдер** не выдана.",
                ephemeral=True,
            )
            return

        # Исключение из статика снимает ТОЛЬКО роль WoW рейдер.
        if target is not None:
            raider_role = target.guild.get_role(WOW_RAIDER_ROLE_ID)
            if raider_role is not None and raider_role in target.roles:
                try:
                    await target.remove_roles(
                        raider_role,
                        reason=f"Исключение из WoW статика: офицер {reviewer.id}",
                    )
                except Exception as exc:
                    LOGGER.exception("Не удалось снять роль WoW рейдер у пользователя %s", target.id)
                    await interaction.followup.send(
                        f"Не удалось снять роль WoW рейдер: {exc}. Статус заявки не изменён.",
                        ephemeral=True,
                    )
                    return

        async with self._state_lock:
            stored_app = self.state["applications"][app_id]
            stored_app["status"] = "excluded"
            stored_app["reviewed_at"] = datetime.now(timezone.utc).isoformat()
            stored_app["reviewed_by"] = reviewer.id
            self._save_state_sync()

        if target is not None:
            await self._sync_existing_wow_nickname(target)
            await self._send_dm(
                target,
                "🚫 **Вы исключены из статика ENEMY.**\n\n"
                "Снята только роль **WoW рейдер**. Роль **WoW гильдия** сохранена.",
            )
        await self._refresh_application_message(interaction, app_id)
        details = (
            "Снята только роль **WoW рейдер**; роль **WoW гильдия** сохранена."
            if target is not None
            else "Пользователь отсутствует на сервере; статус исключения из статика сохранён."
        )
        await interaction.followup.send(f"🚫 Игрок исключён из статика. {details}", ephemeral=True)

    @staticmethod
    def _officer_allowed_mentions() -> discord.AllowedMentions:
        # Разрешаем только явное упоминание роли WoW офицер.
        return discord.AllowedMentions(
            everyone=False,
            users=False,
            roles=[discord.Object(id=WOW_OFFICER_ROLE_ID)],
            replied_user=False,
        )

    def _check_officer_ping_permissions(self, channel: Any) -> None:
        """Пишет понятное предупреждение, если Discord не сможет уведомить роль."""
        try:
            guild = getattr(channel, "guild", None)
            if guild is None:
                return
            role = guild.get_role(WOW_OFFICER_ROLE_ID)
            bot_member = getattr(guild, "me", None)
            if bot_member is None and getattr(self.bot, "user", None) is not None:
                bot_member = guild.get_member(self.bot.user.id)
            if role is None:
                LOGGER.error("Не найдена роль WoW офицер (%s) на сервере %s", WOW_OFFICER_ROLE_ID, guild.id)
                return
            if bot_member is None:
                LOGGER.warning("Не удалось проверить права бота для пинга роли WoW офицер")
                return
            permissions = channel.permissions_for(bot_member)
            if not role.mentionable and not permissions.mention_everyone:
                LOGGER.error(
                    "Discord не отправит пинг роли WoW офицер: роль не упоминаемая, "
                    "а у бота нет права Mention Everyone в канале %s. "
                    "Включите Mentionable у роли или выдайте боту это право в канале.",
                    getattr(channel, "id", "?"),
                )
        except Exception:
            LOGGER.exception("Не удалось проверить возможность пинга роли WoW офицер")

    def render_application_text(self, app_id: str) -> str:
        app = self.state.get("applications", {}).get(app_id, {})
        user_id = int(app.get("user_id", 0))
        timestamp = self._timestamp(app.get("submitted_at"))
        status = app.get("status", "pending")

        if app.get("application_type", "guild") == "static":
            static_status_lines = {
                "pending": "🟡 **Статус:** ожидает рассмотрения заявки в статик",
                "accepted": "✅ **Статус:** игрок принят в статик · роль WoW рейдер выдана",
                "rejected": "❌ **Статус:** заявка не одобрена · можно подать повторно",
                "excluded": "🚫 **Статус:** игрок исключён из статика · роль WoW рейдер снята, WoW гильдия сохранена",
            }
            static_lines = [
                "## Заявка в статик ENEMY",
                f"**Профиль:** <@{user_id}> · `{user_id}` · [Постоянная ссылка](https://discord.com/users/{user_id})",
                f"**Дата подачи:** <t:{timestamp}:F>" if timestamp else "**Дата подачи:** неизвестно",
                "",
                static_status_lines.get(status, "**Статус:** неизвестен"),
                "",
                f"**1. Ник именно так, как в игре: **{self._escape_field(app.get('game_nickname', '—'))}",
                f"**2. Ваш класс и основной спек, офспек: **{self._escape_field(app.get('class_spec', '—'))}",
                f"**3. Рейдовый опыт: **{self._escape_field(app.get('raid_experience', '—'))}",
                f"**4. Подходящее время для рейдов: **{self._escape_field(app.get('availability', '—'))}",
                f"**5. Опыт рейд-лидера или помощника: **{self._escape_field(app.get('raid_lead_experience', '—'))}",
            ]
            return "\n".join(static_lines)

        status_lines = {
            "pending": "🟡 **Статус:** ожидает рассмотрения",
            "accepted": "✅ **Статус:** кандидат принят в гильдию",
            "rejected": "❌ **Статус:** заявка отклонена · можно подать повторно",
            "excluded": "🚫 **Статус:** игрок исключён из гильдии",
        }
        lines = [
            "## Заявка в гильдию ENEMY",
            f"**Профиль:** <@{user_id}> · `{user_id}` · [Постоянная ссылка](https://discord.com/users/{user_id})",
            f"**Дата подачи:** <t:{timestamp}:F>" if timestamp else "**Дата подачи:** неизвестно",
            "",
            status_lines.get(status, "**Статус:** неизвестен"),
            "",
            f"**1. Ник именно так, как в игре: **{self._escape_field(app.get('game_nickname', '—'))}",
            f"**2. Класс и специализация: **{self._escape_field(app.get('class_spec', '—'))}",
            f"**3. Профессии: **{self._escape_field(app.get('professions', '—'))}",
            f"**4. Опыт в WoW: **{self._escape_field(app.get('experience', '—'))}",
        ]
        return "\n".join(lines)

    @staticmethod
    def _escape_field(value: Any) -> str:
        text = str(value or "—").strip()
        text = discord.utils.escape_mentions(text)
        text = discord.utils.escape_markdown(text)
        return text[:1100] or "—"

    @staticmethod
    def _timestamp(value: str | None) -> int | None:
        if not value:
            return None
        try:
            return int(datetime.fromisoformat(value).timestamp())
        except (TypeError, ValueError, OverflowError):
            return None

    # ------------------------------ РЕШЕНИЕ ОФИЦЕРА ------------------------------

    async def handle_application_action(
        self,
        interaction: discord.Interaction,
        app_id: str,
        action: str,
    ) -> None:
        # Не допускаем одновременного принятия и отклонения одной заявки
        # при почти одновременном нажатии кнопок несколькими офицерами.
        lock = self._application_action_locks.setdefault(app_id, asyncio.Lock())
        async with lock:
            app = self.state.get("applications", {}).get(app_id, {})
            if app.get("application_type", "guild") == "static":
                await self._handle_static_application_action_locked(interaction, app_id, action)
            else:
                await self._handle_application_action_locked(interaction, app_id, action)

    async def _handle_application_action_locked(
        self,
        interaction: discord.Interaction,
        app_id: str,
        action: str,
    ) -> None:
        reviewer = interaction.user
        if not isinstance(reviewer, discord.Member) or not any(
            role.id == WOW_OFFICER_ROLE_ID for role in reviewer.roles
        ):
            await interaction.response.send_message(
                "⛔ Рассматривать заявки могут только пользователи с ролью **WoW офицер**.",
                ephemeral=True,
            )
            return

        app = self.state.get("applications", {}).get(app_id)
        if not app:
            await interaction.response.send_message("Заявка не найдена в хранилище.", ephemeral=True)
            return

        expected_status = "pending" if action in {"accept", "reject"} else "accepted"
        if app.get("status") != expected_status:
            await interaction.response.send_message(
                "Эта заявка уже обработана или действие больше недоступно.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        target = await self._fetch_member(int(app.get("guild_id", interaction.guild_id)), int(app["user_id"]))
        if target is None and action == "accept":
            await interaction.followup.send(
                "Пользователь уже отсутствует на сервере. Принять его сейчас невозможно.",
                ephemeral=True,
            )
            return

        if action == "accept":
            if self.is_user_blocked(target.id):
                await interaction.followup.send(
                    "Пользователь находится в списке исключённых и не может быть принят повторно.",
                    ephemeral=True,
                )
                return
            guild_role = target.guild.get_role(WOW_GUILD_ROLE_ID)
            if guild_role is None:
                await interaction.followup.send(
                    f"Не найдена роль WoW гильдия (`{WOW_GUILD_ROLE_ID}`). Проверьте ID роли.",
                    ephemeral=True,
                )
                return

            async with self._state_lock:
                stored_app = self.state["applications"][app_id]
                original_nicks = self.state.setdefault("original_nicknames", {})
                if "original_nick" not in stored_app:
                    stored_app["original_nick"] = original_nicks.pop(str(target.id), target.nick)
                self._save_state_sync()

            try:
                if guild_role not in target.roles:
                    self._silent_role_notifications.add((target.id, WOW_GUILD_ROLE_ID))
                    await target.add_roles(guild_role, reason=f"Принятие в WoW-гильдию: офицер {reviewer.id}")
            except Exception as exc:
                self._silent_role_notifications.discard((target.id, WOW_GUILD_ROLE_ID))
                LOGGER.exception("Не удалось выдать роль WoW гильдия пользователю %s", target.id)
                await interaction.followup.send(
                    f"Не удалось выдать роль WoW гильдия: {exc}", ephemeral=True
                )
                return

            async with self._state_lock:
                stored_app = self.state["applications"][app_id]
                stored_app["status"] = "accepted"
                stored_app["reviewed_at"] = datetime.now(timezone.utc).isoformat()
                stored_app["reviewed_by"] = reviewer.id
                self._save_state_sync()

            nickname_ok = await self._apply_member_nickname(target, app)
            await self._send_dm(
                target,
                "✅ **Поздравляем! Ваша заявка принята.**\n\n"
                "Вы получили роль **WoW гильдия** и стали частью ENEMY. Добро пожаловать! "
                "Следите за новостями и анонсами в Discord гильдии.\n\n"
                "Всем мира и добра — увидимся в Азероте!",
            )
            await self._refresh_application_message(interaction, app_id)
            extra = " Никнейм Discord обновлён." if nickname_ok else " Роль выдана, но никнейм изменить не удалось — проверьте права бота."
            await interaction.followup.send(
                f"✅ Игрок принят в гильдию, роль выдана.{extra}", ephemeral=True
            )
            return

        if action in {"reject", "exclude"}:
            new_status = "rejected" if action == "reject" else "excluded"
            target_id = int(app["user_id"])
            async with self._state_lock:
                stored_app = self.state["applications"][app_id]
                stored_app["status"] = new_status
                stored_app["reviewed_at"] = datetime.now(timezone.utc).isoformat()
                stored_app["reviewed_by"] = reviewer.id
                blocked_users = self.state.setdefault("blocked_users", {})
                if new_status == "excluded":
                    blocked_users[str(target_id)] = {
                        "status": "excluded",
                        "at": datetime.now(timezone.utc).isoformat(),
                        "by": reviewer.id,
                        "application_id": app_id,
                    }
                else:
                    # Отклонение заявки не является постоянным запретом.
                    # Не снимаем более раннюю блокировку, если игрок уже был исключён.
                    previous_block = blocked_users.get(str(target_id))
                    if not (isinstance(previous_block, dict) and previous_block.get("status") == "excluded"):
                        blocked_users.pop(str(target_id), None)
                self._save_state_sync()

            roles_ok = True
            nickname_ok = True
            if target is not None:
                roles_ok = await self._remove_all_wow_roles(target, f"WoW: {new_status} по решению офицера {reviewer.id}")
            if new_status == "excluded":
                if target is not None:
                    nickname_ok = await self._restore_member_nickname(target, app)
                dm_text = (
                    "🚫 **Вы исключены из гильдии ENEMY в World of Warcraft.**\n\n"
                    "Роли WoW гильдии, рейдера и офицера более недоступны. Роль World of Warcraft сохранена, но повторно подать заявку больше нельзя."
                )
            else:
                recruitment_guild_id = (
                    target.guild.id if target is not None
                    else int(app.get("guild_id", interaction.guild_id or 0))
                )
                recruitment_link = (
                    f"https://discord.com/channels/{recruitment_guild_id}/{WOW_RECRUITMENT_CHANNEL_ID}"
                )
                dm_text = (
                    "❌ **Ваша заявка в гильдию ENEMY в World of Warcraft отклонена.**\n\n"
                    "Роли **WoW гильдия**, **WoW рейдер** и **WoW офицер** не выданы. "
                    "Базовая роль **World of Warcraft** сохранена. Отклонение не запрещает "
                    "повторную подачу: вы можете исправить анкету и отправить её заново через "
                    f"[канал набора WoW]({recruitment_link})."
                )
            if target is not None:
                await self._send_dm(target, dm_text)
            await self._refresh_application_message(interaction, app_id)
            if target is None:
                details = (
                    "Пользователь отсутствует на сервере; запрет повторной подачи заявки сохранён."
                    if new_status == "excluded"
                    else "Пользователь отсутствует на сервере; отклонение не блокирует повторную подачу заявки."
                )
            elif roles_ok:
                details = "Роли WoW гильдии, рейдера и офицера сняты; роль World of Warcraft сохранена."
            else:
                details = "Не все дополнительные роли WoW удалось снять — проверьте иерархию ролей и права бота."
            if not nickname_ok:
                details += " Не удалось восстановить прежний никнейм Discord."
            result_text = (
                "❌ Заявка отклонена. Игрок может исправить анкету и подать её повторно. "
                if new_status == "rejected"
                else "🚫 Игрок исключён; повторная подача заявки заблокирована. "
            )
            await interaction.followup.send(result_text + details, ephemeral=True)
            return

        await interaction.followup.send("Неизвестное действие.", ephemeral=True)

    async def _refresh_application_message(self, interaction: discord.Interaction, app_id: str) -> None:
        app = self.state.get("applications", {}).get(app_id, {})
        message_id = app.get("message_id")
        channel_id = app.get("admin_channel_id", WOW_APPLICATIONS_CHANNEL_ID)
        try:
            channel = self.bot.get_channel(int(channel_id)) or await self.bot.fetch_channel(int(channel_id))
            message = await channel.fetch_message(int(message_id))
            await message.edit(
                view=ApplicationMessageView(self, app_id),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception:
            LOGGER.exception("Не удалось обновить сообщение заявки %s", app_id)

    async def _fetch_member(self, guild_id: int, user_id: int) -> discord.Member | None:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return None
        member = guild.get_member(user_id)
        if member is not None:
            return member
        try:
            return await guild.fetch_member(user_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

    # ------------------------------ РОЛИ И НИКНЕЙМ ------------------------------

    async def _remove_all_wow_roles(self, member: discord.Member, reason: str) -> bool:
        # Важно: снимаются только роли членства. Базовая роль World of Warcraft
        # не входит в WOW_MEMBER_ROLE_IDS и не может быть снята этой функцией.
        roles = [role for role in member.roles if role.id in WOW_MEMBER_ROLE_IDS]
        if not roles:
            return True
        try:
            await member.remove_roles(*roles, reason=reason)
            return True
        except Exception:
            LOGGER.exception("Не удалось снять WoW-роли с пользователя %s", member.id)
            return False

    async def _apply_member_nickname(self, member: discord.Member, app: dict[str, Any]) -> bool:
        game_nickname = str(app.get("game_nickname", "")).strip()
        if not game_nickname:
            return False
        tag = "[En-Y]" if any(
            role.id in {WOW_RAIDER_ROLE_ID, WOW_OFFICER_ROLE_ID}
            for role in member.roles
        ) else "[En-Yr]"
        # В Discord ограничение ника — 32 символа вместе с клантегом.
        desired = f"{tag}{game_nickname}"[:32]
        if member.nick == desired:
            return True
        try:
            await member.edit(nick=desired, reason="Клантег World of Warcraft ENEMY")
            return True
        except Exception:
            LOGGER.exception("Не удалось изменить никнейм WoW-игрока %s", member.id)
            return False

    async def _sync_existing_wow_nickname(self, member: discord.Member) -> None:
        app = self._find_active_application(member.id)
        if app:
            await self._apply_member_nickname(member, app)
            return

        # Если роль выдали вручную, клантег всё равно должен соответствовать
        # роли. Сохраняем исходный ник отдельно, чтобы его можно было вернуть.
        uid = str(member.id)
        async with self._state_lock:
            if uid not in self.state.setdefault("original_nicknames", {}):
                self.state["original_nicknames"][uid] = member.nick
                self._save_state_sync()
        base_nick = member.nick or member.name
        for prefix in ("[En-Yr]", "[En-Y]"):
            if base_nick.startswith(prefix):
                base_nick = base_nick[len(prefix):]
                break
        tag = "[En-Y]" if any(
            role.id in {WOW_RAIDER_ROLE_ID, WOW_OFFICER_ROLE_ID}
            for role in member.roles
        ) else "[En-Yr]"
        desired = f"{tag}{base_nick}"[:32]
        if member.nick == desired:
            return
        try:
            await member.edit(
                nick=desired,
                reason="Клантег World of Warcraft ENEMY",
            )
        except Exception:
            LOGGER.exception("Не удалось обновить клантег WoW-игрока %s", member.id)

    async def _restore_member_nickname(self, member: discord.Member, app: dict[str, Any]) -> bool:
        original_nick = app.get("original_nick")
        if "original_nick" not in app:
            uid = str(member.id)
            if uid not in self.state.get("original_nicknames", {}):
                return True
            original_nick = self.state["original_nicknames"].get(uid)
        try:
            await member.edit(
                nick=original_nick,
                reason="Восстановление никнейма после выхода из WoW-гильдии ENEMY",
            )
            async with self._state_lock:
                self.state.get("original_nicknames", {}).pop(str(member.id), None)
                self._save_state_sync()
            return True
        except Exception:
            LOGGER.exception("Не удалось восстановить никнейм пользователя %s", member.id)
            return False

    async def _send_dm(self, member: discord.Member, text: str) -> bool:
        try:
            await member.send(text, allowed_mentions=discord.AllowedMentions.none())
            return True
        except (discord.Forbidden, discord.HTTPException):
            LOGGER.warning("Не удалось отправить ЛС пользователю %s (личные сообщения закрыты?)", member.id)
            return False

    def _welcome_text(self, member: discord.Member) -> str:
        link = f"https://discord.com/channels/{member.guild.id}/{WOW_RECRUITMENT_CHANNEL_ID}"
        return (
            "🧌 **Добро пожаловать в гильдию ENEMY в World of Warcraft!**\n\n"
            "Рады, что вы присоединились к нашему игровому сообществу. Чтобы вступить в гильдию, "
            f"подайте заявку в [канале набора WoW]({link}) — нажмите кнопку «Подать заявку» и заполните форму.\n\n"
            "До встречи в Азероте!"
        )

    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot:
            return
        role_ids = {role.id for role in member.roles}
        if self.is_user_blocked(member.id):
            # Не снимаем и не запрещаем базовую роль World of Warcraft.
            # После исключения запрещены только роли гильдии, рейдера и офицера.
            if role_ids & WOW_MEMBER_ROLE_IDS:
                await self._remove_all_wow_roles(
                    member,
                    "Запрет членских WoW-ролей после исключения",
                )
            if WOW_ACCESS_ROLE_ID in role_ids:
                await self._send_dm(
                    member,
                    "ℹ️ Базовая роль **World of Warcraft** сохранена. Её можно получать и дальше. "
                    "После исключения повторная заявка, а также роли **WoW гильдия**, "
                    "**WoW рейдер** и **WoW офицер** недоступны.",
                )
            return
        if WOW_GUILD_ROLE_ID in role_ids:
            await self._sync_existing_wow_nickname(member)
            await self._send_dm(
                member,
                "👋 С возвращением! Вы уже состоите в гильдии ENEMY в World of Warcraft. "
                "Следите за объявлениями и игровыми активностями в Discord.",
            )
        elif WOW_ACCESS_ROLE_ID in role_ids:
            await self._send_dm(member, self._welcome_text(member))

        for role_id in (WOW_RAIDER_ROLE_ID, WOW_OFFICER_ROLE_ID):
            if role_id in role_ids:
                role = member.guild.get_role(role_id)
                if role:
                    await self._send_dm(
                        member,
                        f"✅ У вас есть роль **{role.name}** в гильдии ENEMY в World of Warcraft.",
                    )

    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if after.bot:
            return

        before_ids = {role.id for role in before.roles}
        after_ids = {role.id for role in after.roles}
        added_wow_roles = (after_ids - before_ids) & WOW_ROLE_IDS
        changed_nickname_roles = {WOW_GUILD_ROLE_ID, WOW_RAIDER_ROLE_ID}.intersection(before_ids ^ after_ids)

        if self.is_user_blocked(after.id) and (after_ids & WOW_MEMBER_ROLE_IDS):
            # Блокируем только членские роли. WOW_ACCESS_ROLE_ID намеренно
            # исключена: её выдача остаётся доступной и она не снимается.
            await self._remove_all_wow_roles(
                after,
                "Запрет членских WoW-ролей после исключения",
            )
            await self._send_dm(
                after,
                "✅ Базовая роль **World of Warcraft** не затронута и остаётся доступной. "
                "После исключения нельзя повторно получить роли **WoW гильдия**, "
                "**WoW рейдер** и **WoW офицер** или подать новую заявку.",
            )
            return

        if WOW_ACCESS_ROLE_ID in added_wow_roles:
            if self.is_user_blocked(after.id):
                await self._send_dm(
                    after,
                    "✅ Вам выдана базовая роль **World of Warcraft**. Она доступна независимо "
                    "от исключения. Повторная заявка и членские роли WoW недоступны.",
                )
            elif WOW_GUILD_ROLE_ID in after_ids:
                await self._send_dm(
                    after,
                    "👋 Добро пожаловать! Вы уже состоите в гильдии ENEMY в World of Warcraft. "
                    "Следите за объявлениями и игровыми активностями в Discord.",
                )
            else:
                await self._send_dm(after, self._welcome_text(after))

        for role_id in added_wow_roles - {WOW_ACCESS_ROLE_ID, WOW_GUILD_ROLE_ID}:
            silent_key = (after.id, role_id)
            if silent_key in self._silent_role_notifications:
                self._silent_role_notifications.discard(silent_key)
                continue
            role = after.guild.get_role(role_id)
            if role:
                await self._send_dm(
                    after,
                    f"✅ Вам выдана роль **{role.name}** в гильдии ENEMY в World of Warcraft.",
                )

        if WOW_GUILD_ROLE_ID in added_wow_roles:
            silent_key = (after.id, WOW_GUILD_ROLE_ID)
            if silent_key in self._silent_role_notifications:
                self._silent_role_notifications.discard(silent_key)
            else:
                await self._send_dm(
                    after,
                    "✅ Вам выдана роль **WoW гильдия**. Добро пожаловать в состав ENEMY! Если хотите участвовать в рейдах, подайте еще дополнительную заявку в статик: <https://discord.com/channels/734494109032513699/1578100672484614204>",
                )

        if changed_nickname_roles:
            if WOW_GUILD_ROLE_ID in after_ids:
                await self._sync_existing_wow_nickname(after)
            elif WOW_GUILD_ROLE_ID in before_ids:
                app = self._find_active_application(after.id)
                if app:
                    await self._restore_member_nickname(after, app)


# ============================== COMPONENTS V2 ==============================


class RecruitmentLayoutView(discord.ui.LayoutView):
    """Публикация набора в гильдию с отдельной кнопкой вступления."""

    def __init__(self, module: WorldOfWarcraftModule):
        super().__init__(timeout=None)
        self.module = module

        apply_button = discord.ui.Button(
            label="📝 Подать заявку в гильдию",
            style=discord.ButtonStyle.primary,
            custom_id="wow_recruitment_apply",
        )

        async def _callback(interaction: discord.Interaction):
            await self.module.open_application_modal(interaction)

        apply_button.callback = _callback
        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(WOW_RECRUITMENT_TEXT),
                discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.large),
                discord.ui.ActionRow(apply_button),
                accent_color=9881319,
            )
        )


class StaticRecruitmentLayoutView(discord.ui.LayoutView):
    """Отдельная публикация набора в статик."""

    def __init__(self, module: WorldOfWarcraftModule):
        super().__init__(timeout=None)
        self.module = module

        apply_button = discord.ui.Button(
            label="🛡️ Подать заявку в статик",
            style=discord.ButtonStyle.success,
            custom_id="wow_static_apply",
        )

        async def _callback(interaction: discord.Interaction):
            await self.module.open_static_application_modal(interaction)

        apply_button.callback = _callback
        static_recruitment_text = (
            "## 🛡️ Гильдия ENEMY — набор в статик открыт!\n\n"
            "Для подачи заявки в статик ваш персонаж должен быть **60-го уровня**.\n\n"
            "Чтобы подать заявку, нажмите кнопку ниже.\n\n"
            f"По всем вопросам обращайтесь к <@{WOW_STATIC_CONTACT_USER_ID}>."
        )
        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(static_recruitment_text),
                discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.large),
                discord.ui.ActionRow(apply_button),
                accent_color=9881319,
            )
        )


class WoWApplicationModal(discord.ui.Modal):
    def __init__(self, module: WorldOfWarcraftModule):
        super().__init__(title="Заявка в гильдию ENEMY")
        self.module = module
        self.game_nickname = discord.ui.TextInput(
            label="Ник именно так, как в игре",
            placeholder="Например, Thrall Striker",
            required=True,
            max_length=26,
        )
        self.class_spec = discord.ui.TextInput(
            label="Класс и специализация",
            placeholder="Например, Паладин — Воздаяние",
            required=True,
            max_length=100,
        )
        self.professions = discord.ui.TextInput(
            label="Профессии на данный момент",
            placeholder="Например, Горное дело и Кузнечное дело",
            required=True,
            max_length=150,
        )
        self.experience = discord.ui.TextInput(
            label="Опыт в WoW",
            placeholder="В какие дополнения играли и примерно как долго?",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=1000,
        )
        self.add_item(self.game_nickname)
        self.add_item(self.class_spec)
        self.add_item(self.professions)
        self.add_item(self.experience)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.module.submit_application(
            interaction,
            self.game_nickname.value,
            self.class_spec.value,
            self.professions.value,
            self.experience.value,
        )


class WoWStaticApplicationModal(discord.ui.Modal):
    def __init__(self, module: WorldOfWarcraftModule):
        super().__init__(title="Заявка в статик ENEMY")
        self.module = module
        self.game_nickname = discord.ui.TextInput(
            label="Ник именно так, как в игре",
            placeholder="Например, Thrall Striker",
            required=True,
            max_length=26,
        )
        self.class_spec = discord.ui.TextInput(
            label="Класс и основной спек, офспек",
            placeholder="Укажите класс, основной спек и, если есть, офспек",
            required=True,
            max_length=200,
        )
        self.raid_experience = discord.ui.TextInput(
            label="Рейдовый опыт",
            placeholder="Есть ли рейдовый опыт? Если да, опишите его",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=1000,
        )
        self.availability = discord.ui.TextInput(
            label="Какое время для рейдов вам подходит?",
            placeholder=(
                "1) ЧТ–ПТ (19:30–22:30) / 2) ПТ–СБ (19:30–22:30) / "
                "3) СБ–ВС (19:30–22:30); 4) Другое: ..."
            ),
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=500,
        )
        self.raid_lead_experience = discord.ui.TextInput(
            label="Опыт рейд-лидера или помощника",
            placeholder="Есть ли такой опыт? Если да, опишите его",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=1000,
        )
        self.add_item(self.game_nickname)
        self.add_item(self.class_spec)
        self.add_item(self.raid_experience)
        self.add_item(self.availability)
        self.add_item(self.raid_lead_experience)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.module.submit_static_application(
            interaction,
            self.game_nickname.value,
            self.class_spec.value,
            self.raid_experience.value,
            self.availability.value,
            self.raid_lead_experience.value,
        )


class ApplicationMessageView(discord.ui.LayoutView):
    def __init__(self, module: WorldOfWarcraftModule, app_id: str):
        super().__init__(timeout=None)
        self.module = module
        self.app_id = app_id
        app = module.state.get("applications", {}).get(app_id, {})
        status = app.get("status", "pending")
        children: list[Any] = []
        if status == "pending":
            # Упоминание находится внутри Components V2 (TextDisplay):
            # обычный content вместе с LayoutView отправлять нельзя.
            children.append(discord.ui.TextDisplay(f"<@&{WOW_OFFICER_ROLE_ID}>"))

        children.append(discord.ui.TextDisplay(module.render_application_text(app_id)))

        is_static_application = app.get("application_type", "guild") == "static"
        custom_prefix = "wow_static_app" if is_static_application else "wow_app"

        if status == "pending":
            children.append(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
            accept_button = discord.ui.Button(
                label="✅ Принять в статик" if is_static_application else "✅ Принять",
                style=discord.ButtonStyle.success,
                custom_id=f"{custom_prefix}:{app_id}:accept",
            )
            reject_button = discord.ui.Button(
                label="❌ Не принимать" if is_static_application else "❌ Не принять",
                style=discord.ButtonStyle.danger,
                custom_id=f"{custom_prefix}:{app_id}:reject",
            )

            async def _accept(interaction: discord.Interaction):
                await self.module.handle_application_action(interaction, self.app_id, "accept")

            async def _reject(interaction: discord.Interaction):
                await self.module.handle_application_action(interaction, self.app_id, "reject")

            accept_button.callback = _accept
            reject_button.callback = _reject
            children.append(discord.ui.ActionRow(accept_button, reject_button))

        elif status == "accepted":
            children.append(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
            exclude_button = discord.ui.Button(
                label="🚫 Исключить из статика" if is_static_application else "🚫 Исключить",
                style=discord.ButtonStyle.danger,
                custom_id=f"{custom_prefix}:{app_id}:exclude",
            )

            async def _exclude(interaction: discord.Interaction):
                await self.module.handle_application_action(interaction, self.app_id, "exclude")

            exclude_button.callback = _exclude
            children.append(discord.ui.ActionRow(exclude_button))

        self.add_item(discord.ui.Container(*children, accent_color=9881319))
