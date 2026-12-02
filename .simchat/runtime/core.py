"""SimChat 本体对话核心（液压系统的承压层）。

独立于任何宿主：不 import rigard/kirara，不依赖 ModLoader。
职责：配置加载 → 会话取/建 → 拼 messages → provider 流式 → 落盘 → SSE 事件。
事件契约见 simchat/spec/events.md §6。
"""

import json
import os
import threading

from . import (
    provider_config,
    settings as settings_mod,
    profile as profile_mod,
    vendors,
    workspace as workspace_mod,
    usage as usage_mod,
    secrets as secrets_mod,
    eject as eject_mod,
)
from .providers import ProviderError, create_provider
from .store import SessionStore

DEFAULT_CONFIG = {
    "provider": "auto",
    "ollama": {"model": "televideo-ai/JRVS-7B-1.2.2:latest", "keep_alive": "30m", "options": {}},
    "openai_compat": {"api_base": "", "api_key": "", "model_name": ""},
    "anthropic": {"api_base": "https://api.anthropic.com", "api_key": "", "model_name": ""},
    "system_prompt": "",
    "max_history": 40,
    # Orbiter：复杂任务先本地 JRVS 润色，再派发给该云端模型（可在 data/config.json 覆盖）
    "orbiter": {"target_model": "qwen4-max"},
    "agent": {
        "max_turns": 10,
        "workdir": "",
        "approval_ttl": 600,
        "shell_enabled": False,
        "shell_timeout": 10,
    },
}


class SimChatCore:
    def __init__(self, root=None):
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # simchat/
        self.data_root = root or os.path.join(base, "data")
        os.makedirs(self.data_root, exist_ok=True)
        self.config_path = os.path.join(self.data_root, "config.json")
        self.config = self._load_config()
        # 旧配置里的明文 API Key 在首次加载时加密落盘（幂等，失败不影响启动）
        try:
            secrets_mod.migrate(self.data_root)
        except Exception as error:
            print("[SimChat] 凭据加密迁移失败：%s" % error)
        self.store = SessionStore(
            os.path.join(self.data_root, "sessions"),
            max_history=self.config.get("max_history", 40),
        )
        # 每个会话的生成轮次锁：同一会话同一时刻只允许一轮生成，
        # 避免网页端与桌宠端并发写入同一份会话文件造成上下文错乱。
        self._session_locks = {}
        self._session_locks_guard = threading.Lock()
        # 每日 token 用量追踪器 + 后端 quota 硬闸
        self.usage = usage_mod.UsageTracker(self.data_root)

    def _load_config(self):
        cfg = dict(DEFAULT_CONFIG)
        cfg["ollama"] = dict(DEFAULT_CONFIG["ollama"])
        cfg["openai_compat"] = dict(DEFAULT_CONFIG["openai_compat"])
        cfg["anthropic"] = dict(DEFAULT_CONFIG["anthropic"])
        cfg["agent"] = dict(DEFAULT_CONFIG["agent"])
        cfg["orbiter"] = dict(DEFAULT_CONFIG["orbiter"])
        try:
            if os.path.exists(self.config_path):
                with open(self.config_path, "r", encoding="utf-8") as f:
                    user = json.load(f)
                for k, v in user.items():
                    if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                        cfg[k].update(v)
                    else:
                        cfg[k] = v
        except Exception as e:
            print(f"[SimChat] 配置加载失败，使用默认值: {e}")
        return secrets_mod.decrypt_config(cfg, self.data_root)

    def _provider(self, name):
        """把协议 id / 厂牌 id 解析成一次调用所需的账户视图，再交给传输层工厂。"""
        target = vendors.resolve_target(self.config, name)
        if not target:
            raise ProviderError(vendors.error_for(name))
        return create_provider(target["transport"], target["conf"])

    def resolve_provider(self, preferred=None):
        """解析本次实际使用的服务商；返回 (provider_id, error_message)。

        `preferred` 为 None 时读配置里的首选（可能是 auto），也接受厂牌 id。
        没有任何可用服务商、或显式指定的服务商不可用时返回 (None, 原因)。
        """
        status = provider_config.summarize(self.config)
        # 只统计真实服务商；auto 是虚拟项，由 status["resolved"] 决定实际调用谁
        available = [
            item
            for item in status["providers"]
            if item["available"] and item["id"] != provider_config.AUTO_ID
        ]
        if not available:
            return None, "尚未配置可用的服务商，请先完成服务商配置。"

        chosen = str(preferred or self.config.get("provider") or provider_config.AUTO_ID).strip()
        if chosen != provider_config.AUTO_ID:
            # 厂牌 id 归一化为协议 id，可用性判断与历史调用方都按协议 id 工作
            transport = vendors.transport_of(chosen)
            if transport:
                chosen = transport
        if chosen == provider_config.AUTO_ID or chosen not in [item["id"] for item in available]:
            # Auto Model 或首选不可用：交给 summarize 给出的「当前最优」服务商
            resolved = status.get("resolved") or available[0]["id"]
            preferred_id = str(preferred or "").strip()
            preferred_id = vendors.transport_of(preferred_id) or preferred_id
            if preferred_id and preferred_id != provider_config.AUTO_ID and preferred_id != resolved:
                return None, "服务商不可用: %s" % preferred
            chosen = resolved
        return chosen, None

    # ---------------- 会话 CRUD ----------------

    def list_sessions(self):
        return self.store.list()

    def create_session(self):
        return self.store.create()

    def get_session(self, sid):
        return self.store.get(sid)

    def delete_session(self, sid):
        return self.store.delete(sid)

    def update_session_overrides(self, sid, overrides):
        """安全地更新 per-session overrides（白名单字段 + 合法值由 store 校验）。"""
        result = self.store.update_overrides(sid, overrides)
        if result is None:
            raise ValueError("会话不存在: %s" % sid)
        return result

    # ---------------- 服务商 ----------------

    def provider_status(self):
        """重新读取磁盘配置并检测可用服务商。"""
        self.config = self._load_config()
        return provider_config.summarize(self.config)

    def has_available_provider(self):
        return bool(self.provider_status().get("available"))

    def save_provider(self, provider, payload, activate=True):
        self.config = provider_config.save(
            self.data_root, provider, payload, self.config, activate=activate
        )
        return provider_config.summarize(self.config)

    def test_provider(self, provider, payload):
        result = provider_config.test(provider, payload, self.config)
        if result.get("ok"):
            # 记住「已验证」，预检抖动时不把配好的服务商误判为不可用
            self.config = provider_config.mark_verified(
                self.data_root, provider, self.config
            )
        return result

    def discover_provider(self, provider, payload):
        """手动触发模型列表发现。用于前端填完 API Base + Key 后拉模型下拉。"""
        return provider_config.discover_models(provider, payload, self.config)

    # ---------------- 用户档案 ----------------

    def has_profile(self):
        """是否已有用户档案。启动时前端据此决定是否进注册页。"""
        return profile_mod.has_profile(self.data_root)

    def load_profile(self):
        return profile_mod.load_profile(self.data_root)

    def save_profile(self, payload):
        try:
            return profile_mod.save_profile(self.data_root, payload)
        except ValueError as e:
            raise ValueError(str(e))

    # ---------------- 基础设置 ----------------

    def load_settings(self):
        return settings_mod.load(self.data_root)

    def save_settings(self, updates):
        return settings_mod.save(self.data_root, self.load_settings(), updates)

    def reset_settings(self, scope="settings"):
        return settings_mod.reset(self.data_root, scope=scope)

    # ---------------- 工作目录（workspace） ----------------

    def workspace_status(self):
        return workspace_mod.load(self.data_root)

    def save_workspace(self, path):
        return workspace_mod.save(self.data_root, path)

    def clear_workspace(self):
        return workspace_mod.clear(self.data_root)

    def browse_workspace(self, path=None):
        return workspace_mod.browse(path)

    def read_workspace_file(self, path):
        return workspace_mod.read_file(path)

    def is_workspace_ready(self):
        """已选择工作目录且目录仍存在，才允许对话 / Agent 运行。"""
        status = self.workspace_status()
        return bool(status["configured"] and status["exists"])

    # ---------------- Agent 支持 ----------------

    def agent_options(self):
        """Agent 运行参数（config.json 的 agent 段；全部有安全边界）。"""
        self.config = self._load_config()
        raw = self.config.get("agent") or {}

        def _int(value, default, low, high):
            try:
                return max(low, min(int(value), high))
            except (TypeError, ValueError):
                return default

        workdir = str(raw.get("workdir") or "").strip()
        if workdir and not os.path.isabs(workdir):
            # 相对路径锚定到 simchat 根（runtime/core.py 上两级）
            base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            workdir = os.path.abspath(os.path.join(base, workdir))

        # 工作目录与 Agent 沙箱耦合：用户在前端选择的 workspace 优先作为工具根目录
        ws = workspace_mod.load(self.data_root)
        if ws["configured"] and ws["exists"]:
            workdir = ws["path"]

        return {
            "max_turns": _int(raw.get("max_turns"), 10, 1, 25),
            "workdir": workdir,
            "approval_ttl": _int(raw.get("approval_ttl"), 600, 30, 86400),
            "shell_enabled": bool(raw.get("shell_enabled")),
            "shell_timeout": _int(raw.get("shell_timeout"), 10, 1, 30),
        }

    def resolve_equipped(self, agent):
        """解析实例的装备集合：None = 不限制（旧实例）；列表 = 只允许这些能力名。"""
        if not isinstance(agent, dict):
            return None
        value = agent.get("equipped")
        if not isinstance(value, list):
            return None
        out = []
        for item in value:
            name = str(item or "").strip()
            if name and name not in out:
                out.append(name)
        return out

    def generate(self, prompt, system_msg=None, provider=None, model=None,
                 temperature=0.7, max_tokens=1024,
                 top_p=None, repetition_penalty=None):
        """Agent 模式使用的一次性生成：收集流式增量后返回完整文本。"""
        self.config = self._load_config()
        chosen, error = self.resolve_provider(provider)
        if error:
            raise ProviderError(error)

        messages = []
        if system_msg:
            messages.append({"role": "system", "content": system_msg})
        messages.append({"role": "user", "content": prompt})

        prov = self._provider(chosen)
        pieces = []
        upstream = prov.stream_chat(
            messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            top_p=top_p,
            repetition_penalty=repetition_penalty,
        )
        try:
            for piece in upstream:
                # FORCE EJECT：模型流也要立刻断，不等整段生成结束
                if eject_mod.occupied():
                    break
                pieces.append(piece)
        finally:
            close = getattr(upstream, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        text = "".join(pieces).strip()
        if not text:
            if eject_mod.occupied():
                return ""
            raise ProviderError("模型返回为空")
        return text

    # ---------------- 对话 ----------------

    def _try_acquire_session_lock(self, sid):
        """非阻塞获取会话轮次锁；已在生成中则返回 None。"""
        with self._session_locks_guard:
            lock = self._session_locks.get(sid)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[sid] = lock
        return lock if lock.acquire(blocking=False) else None

    def _append_failure(self, sid, message, note):
        """失败回合也落盘：用户消息 + 标记性错误回复，避免刷新后整轮对话消失。

        重试/重新生成时磁盘里可能已有同一条用户消息，这里去重，避免重复追加。
        """
        try:
            sess = self.store.get(sid) or {}
            history = sess.get("messages") or []
            last = history[-1] if history else None
            already = (
                isinstance(last, dict)
                and last.get("role") == "user"
                and (last.get("content") or "") == message
            )
            if not already:
                self.store.append(sid, "user", message)
            self.store.append(sid, "assistant", note)
        except Exception:
            pass

    def chat_stream(self, message, session_id=None, provider=None, model=None,
                    system=None, temperature=0.7, max_tokens=1024,
                    regenerate=False, top_p=None, repetition_penalty=None,
                    abort_event=None):
        """生成 SSE 事件 dict：chat_started → token* → final | error | aborted。

        abort_event：外部取消信号。每个分块前检查一次，命中后停止上游流、
        保存已经生成的部分并返回 aborted。
        """
        abort_event = abort_event or threading.Event()
        self.config = self._load_config()  # 热加载，改配置免重启

        # 后端 quota 硬闸（从 settings.json 读 limit；0 = 不限额）
        ok, reason, _usage, _quota_cfg = self.usage.check_quota(self.data_root)
        if not ok:
            yield {
                "event": "error",
                "code": "quota_exceeded",
                "message": reason,
            }
            return

        chosen, error = self.resolve_provider(provider)
        if error:
            yield {
                "event": "error",
                "code": "provider_unavailable",
                "message": error,
            }
            return

        sess = self.store.get_or_create(session_id, mode="chat")
        # 会话模式隔离：对话模式不复用 Agent 会话，避免两种上下文互相污染
        if sess.get("mode") != "chat":
            sess = self.store.create(mode="chat")
        sid = sess["id"]

        # 同一会话同时只允许一轮生成：另一端正在生成时立即返回 session_busy，
        # 不排队、不覆盖，由调用方稍后重试。
        turn_lock = self._try_acquire_session_lock(sid)
        if turn_lock is None:
            yield {
                "event": "error",
                "code": "session_busy",
                "message": "该会话正在生成回复，请稍后再发送。",
                "session_id": sid,
            }
            return

        try:
            # 拿到轮次锁后重读一次：上一轮可能在取快照与加锁之间刚写完
            sess = self.store.get(sid) or sess
            if regenerate:
                self.store.trim_last_assistant(sid)
            yield {"event": "chat_started", "schema": 1, "session_id": sid}

            if abort_event.is_set() or eject_mod.occupied():
                yield {"event": "aborted", "session_id": sid, "content": ""}
                return

            history = [{"role": m["role"], "content": m["content"]}
                       for m in sess.get("messages", [])]
            messages = []
            sys_text = system if system is not None else (self.config.get("system_prompt") or "")
            if sys_text:
                messages.append({"role": "system", "content": sys_text})
            messages.extend(history)
            messages.append({"role": "user", "content": message})

            prov = self._provider(chosen)
            pieces = []
            try:
                upstream = prov.stream_chat(messages, model=model,
                                            temperature=temperature, max_tokens=max_tokens,
                                            top_p=top_p, repetition_penalty=repetition_penalty)
                try:
                    for piece in upstream:
                        if abort_event.is_set() or eject_mod.occupied():
                            break
                        pieces.append(piece)
                        yield {"event": "token", "content": piece}
                finally:
                    close = getattr(upstream, "close", None)
                    if callable(close):
                        try:
                            close()
                        except Exception:
                            pass
            except ProviderError as e:
                self._append_failure(sid, message, "⚠ 模型调用失败：%s" % e)
                yield {"event": "error", "message": str(e)}
                return
            except Exception as e:
                self._append_failure(sid, message, "⚠ 本体对话异常：%s" % e)
                yield {"event": "error", "message": f"本体对话异常: {e}"}
                return

            if abort_event.is_set() or eject_mod.occupied():
                partial = "".join(pieces).strip()
                if partial:
                    self.store.append(sid, "user", message)
                    self.store.append(sid, "assistant", partial)
                else:
                    # 中止且没有产生任何内容：也保留用户消息与中止标记
                    self._append_failure(sid, message, "⚠ 生成已中止（未产生内容）。")
                yield {"event": "aborted", "content": partial, "session_id": sid}
                return

            full = "".join(pieces).strip()
            if not full:
                self._append_failure(sid, message, "⚠ 模型返回为空，请重试。")
                yield {"event": "error", "message": "模型返回为空"}
                return

            self.store.append(sid, "user", message)
            self.store.append(sid, "assistant", full)
            yield {"event": "final", "content": full, "session_id": sid}

            # 用量记录：用 store._estimate_tokens 做后端估算（与前端口径一致）
            try:
                input_tok = self.store._estimate_tokens(messages)
                output_tok = self.store._estimate_tokens([{"role": "assistant", "content": full}])
                self.usage.record(input_tokens=input_tok, output_tokens=output_tok)
            except Exception:
                pass
        finally:
            turn_lock.release()
