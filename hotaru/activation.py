from __future__ import annotations

import __future__
import asyncio
import inspect
import logging
from dataclasses import dataclass
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable, cast

from .modules import HmodLoader, LoadedModule
from .tasks import TaskSupervisor
from relay.firewall import install_secure_random, module_scope


log = logging.getLogger(__name__)
_template_stack: ContextVar[tuple[str, ...]] = ContextVar("template_stack", default=())


class ActivationError(RuntimeError):
    pass


@dataclass(frozen=True)
class ActiveModule:
    loaded: LoadedModule
    context: Any


Starter = Callable[[LoadedModule], Any]


@dataclass(frozen=True)
class ModuleInstance:
    loaded: LoadedModule
    namespace: dict[str, Any]
    commands: tuple[str, ...]


class ModuleBinder:
    def bind(self, loaded: LoadedModule, namespace: dict[str, Any], kernel: Any, *, is_kernel: bool = False, sandbox: bool = False) -> tuple[str, ...]:
        handlers: list[tuple[str, Any]] = []
        for name in loaded.manifest.commands:
            if not name or any(c.isspace() for c in name):
                import traceback; traceback.print_exc(); raise ActivationError(f"module command is invalid: {name}")
            handler = namespace.get(f"command_{name}") or namespace.get(f"command_{name.replace('-', '_')}") or namespace.get(name)
            if not sandbox and not callable(handler):
                import traceback; traceback.print_exc(); raise ActivationError(f"module handler is missing: {name}")
            handlers.append((name, handler))

        inline_handlers: list[tuple[str, Any]] = []
        for name in getattr(loaded.manifest, "inline_commands", ()):
            if not name or any(c.isspace() for c in name):
                import traceback; traceback.print_exc(); raise ActivationError(f"module inline command is invalid: {name}")
            handler = namespace.get(f"inline_{name}") or namespace.get(f"inline_{name.replace('-', '_')}") or namespace.get(name)
            if not sandbox and not callable(handler):
                import traceback; traceback.print_exc(); raise ActivationError(f"module inline handler is missing: {name}")
            inline_handlers.append((name, handler))
        
        watcher_handlers: list[tuple[str, Any]] = []
        for name in loaded.manifest.watchers:
            if not name or any(c.isspace() for c in name):
                import traceback; traceback.print_exc(); raise ActivationError(f"module watcher is invalid: {name}")
            handler = namespace.get(f"watcher_{name}") or namespace.get(f"watcher_{name.replace('-', '_')}") or namespace.get(name)
            if not sandbox and not callable(handler):
                import traceback; traceback.print_exc(); raise ActivationError(f"watcher handler is missing: {name}")
            watcher_handlers.append((name, handler))

        bot_handlers: list[tuple[str, Any]] = []
        for name in getattr(loaded.manifest, "bot_commands", ()):
            if not name or any(c.isspace() for c in name):
                import traceback; traceback.print_exc(); raise ActivationError(f"module bot command is invalid: {name}")
            handler = namespace.get(f"bot_{name}") or namespace.get(f"command_{name}") or namespace.get(f"bot_{name.replace('-', '_')}") or namespace.get(name)
            if not sandbox and not callable(handler):
                import traceback; traceback.print_exc(); raise ActivationError(f"module bot handler is missing: {name}")
            bot_handlers.append((name, handler))

        from .registry import KERNEL_MODULES
        reserved = loaded.manifest.module_id in KERNEL_MODULES
        aliases = kernel.registry.alias_map()
        bound_inline: list[str] = []
        bound: list[str] = []
        bound_watchers: list[str] = []
        bound_bot: list[str] = []
        try:
            if is_kernel:
                kernel.registry.register_kernel_module(loaded.manifest.module_id)
            for name, handler in handlers:
                kernel.registry.register(
                    name,
                    handler,
                    module_id=loaded.manifest.module_id,
                    kernel=is_kernel,
                    sandbox=sandbox,
                )
                bound.append(name)
            for name, handler in bot_handlers:
                kernel.registry.register_bot(
                    name,
                    handler,
                    module_id=loaded.manifest.module_id,
                    kernel=is_kernel,
                    sandbox=sandbox,
                )
                bound_bot.append(name)
            for name, handler in watcher_handlers:
                kernel.registry.register_watcher(name, handler, module_id=loaded.manifest.module_id, sandbox=sandbox)
                bound_watchers.append(name)
            for name, handler in inline_handlers:
                kernel.inline_registry.register(name, handler, module_id=loaded.manifest.module_id, sandbox=sandbox)
                bound_inline.append(name)
            for alias, command in (loaded.manifest.aliases or {}).items():
                kernel.registry.register_alias(alias, command)
        except Exception as exc:
            for name in bound:
                kernel.registry.unregister_kernel(name, module_id=loaded.manifest.module_id)
            for name in bound_bot:
                kernel.registry.unregister_bot(name, module_id=loaded.manifest.module_id)
            for name in bound_inline:
                kernel.inline_registry.unregister(name, module_id=loaded.manifest.module_id)
            for name in bound_watchers:
                kernel.registry.unregister_watcher(name, loaded.manifest.module_id)
            for key in kernel.registry.alias_map():
                if key not in aliases:
                    kernel.registry.unregister_alias(key)
            for key, command in aliases.items():
                kernel.registry.register_alias(key, command)
            if is_kernel and not reserved:
                KERNEL_MODULES.discard(loaded.manifest.module_id)
            import traceback; traceback.print_exc(); raise ActivationError(f"module command binding failed: {loaded.manifest.module_id}") from exc
        return tuple(bound)

    def unbind(self, loaded: LoadedModule, commands: tuple[str, ...], kernel: Any, *, is_kernel: bool = False) -> None:
        for name in commands:
            if is_kernel and hasattr(kernel.registry, "unregister_kernel"):
                kernel.registry.unregister_kernel(name, module_id=loaded.manifest.module_id)
            else:
                kernel.unregister_module_command(loaded.manifest.module_id, name)
        for name in getattr(loaded.manifest, "bot_commands", ()):
            kernel.registry.unregister_bot(name, module_id=loaded.manifest.module_id)
        for name in getattr(loaded.manifest, "inline_commands", ()):
            kernel.inline_registry.unregister(name, module_id=loaded.manifest.module_id)
        for name in loaded.manifest.watchers:
            kernel.registry.unregister_watcher(name, loaded.manifest.module_id)
        for alias in (loaded.manifest.aliases or {}):
            kernel.registry.unregister_alias(alias)

    def bind_sandbox(self, loaded: LoadedModule, kernel: Any) -> tuple[str, ...]:
        return self.bind(loaded, {}, kernel, sandbox=True)


class ModuleManager:
    def __init__(
        self,
        loader: HmodLoader | None = None,
        *,
        timeout: float = 5.0,
        tasks: TaskSupervisor | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.loader = loader or HmodLoader()
        self.binder = ModuleBinder()
        self.timeout = timeout
        self.tasks = tasks
        self.form_cleanup: Callable[[str], Any] | None = None
        self._active: dict[str, ActiveModule] = {}
        self._activating: set[str] = set()
        self._stopping: dict[str, asyncio.Task[bool]] = {}
        self._bindings: dict[str, tuple[Any, tuple[str, ...], bool]] = {}                               
        self._rehydrators: dict[str, Callable[[dict[str, Any]], Any]] = {}
        self._sandbox_ref: Any = None
        self._booting = False
        self._deferred_rise: list[tuple[ActiveModule, Callable[[], Any]]] = []
    def _register_rehydrator(self, module_id: str, namespace: dict[str, Any]) -> None:
        callback = namespace.get("rehydrate_form")
        if callable(callback):
            self._rehydrators[module_id] = callback

    async def _run_lifecycle(self, hook: Any, context: Any, module_id: str = "") -> None:
        if not callable(hook):
            return
        with module_scope(module_id):
            if len(inspect.signature(hook).parameters) == 0:
                result = hook()
            else:
                result = hook(context)
            if inspect.isawaitable(result):
                await asyncio.wait_for(result, timeout=max(self.timeout, 15.0))

    async def _rise_host(self, loaded: LoadedModule, namespace: dict[str, Any], kernel: Any, context: Any) -> None:
        if not loaded.manifest.rise:
            return
        await self._run_lifecycle(namespace.get(loaded.manifest.rise), context, loaded.manifest.module_id)

    async def _fade_host(self, loaded: LoadedModule, namespace: dict[str, Any], context: Any) -> None:
        if not loaded.manifest.fade:
            return
        try:
            await self._run_lifecycle(namespace.get(loaded.manifest.fade), context, loaded.manifest.module_id)
        except Exception as exc:
            log.error("module fade failed: %s", type(exc).__name__, exc_info=exc)

    async def _rise_sandbox(self, loaded: LoadedModule, sandbox: Any, context: Any) -> None:
        if not loaded.manifest.rise:
            return
        await asyncio.wait_for(sandbox.call(
            loaded.manifest.module_id,
            loaded.manifest.rise,
            [],
            {"source": "lifecycle"},
            target=loaded.manifest.rise,
            context=context,
        ), timeout=self.timeout)

    async def _fade_sandbox(self, loaded: LoadedModule, sandbox: Any, context: Any) -> None:
        if not loaded.manifest.fade:
            return
        try:
            await asyncio.wait_for(
                sandbox.call(
                    loaded.manifest.module_id,
                    loaded.manifest.fade,
                    [],
                    {"source": "lifecycle"},
                    target=loaded.manifest.fade,
                    context=context,
                ),
                timeout=min(self.timeout, 2.0),
            )
        except Exception as exc:
            log.error("sandbox fade failed: %s", type(exc).__name__, exc_info=exc)

    def begin_boot(self) -> None:
        self._booting = True

    async def _safe_deferred_rise(self, active: ActiveModule, runner: Callable[[], Any]) -> None:
        if self._active.get(active.loaded.manifest.module_id) is not active:
            return
        try:
            await runner()
        except Exception as exc:
            log.error("deferred rise failed: %s", type(exc).__name__, exc_info=exc)
            binding = self._bindings.get(active.loaded.manifest.module_id)
            if binding is None or not binding[2]:
                await self.deactivate(active.loaded.manifest.module_id)

    async def end_boot(self) -> None:
        self._booting = False
        pending = self._deferred_rise
        self._deferred_rise = []
        if pending:
            await asyncio.gather(
                *[self._safe_deferred_rise(active, runner) for active, runner in pending],
                return_exceptions=True,
            )

    def rehydrate_form(self, module_id: str, payload: dict[str, Any]) -> Any:
        callback = self._rehydrators.get(module_id)
        if callback is None:
            return None
        return callback(payload)

    async def activate(
        self,
        path: str | Path,
        starter: Starter,
        *,
        health: Callable[[Any], Any] | None = None,
    ) -> ActiveModule:
        loaded = self.loader.load(path)
        module_id = loaded.manifest.module_id
        if module_id in self._active:
            import traceback; traceback.print_exc(); raise ActivationError(f"module is already active: {module_id}")
        context: Any = None
        try:
            context = starter(loaded)
            if inspect.isawaitable(context):
                context = await asyncio.wait_for(context, timeout=self.timeout)
            if health is not None:
                result = health(context)
                if inspect.isawaitable(result):
                    with module_scope():
                        result = await asyncio.wait_for(result, timeout=self.timeout)
                if result is False:
                    raise RuntimeError("health check returned false")
        except Exception as exc:
            await self._cleanup(context if "context" in locals() else None)
            import traceback; traceback.print_exc(); raise ActivationError(f"module activation failed: {module_id}") from exc
        active = ActiveModule(loaded, context)
        self._active[module_id] = active
        return active

    async def activate_source(
        self,
        path: str | Path,
        kernel: Any,
        *,
        health: Callable[[ModuleInstance], Any] | None = None,
        sandbox: Any = None,
        is_kernel: bool = False,
    ) -> ActiveModule:
        loaded = self.loader.load(path)
        module_id = loaded.manifest.module_id
        if module_id in self._active or module_id in self._activating or module_id in self._stopping:
            raise ActivationError(f"module is already active or changing: {module_id}")
        from .registry import KERNEL_MODULES
        reserved = module_id in KERNEL_MODULES
        aliases = kernel.registry.alias_map()
        self._activating.add(module_id)
        try:
            return await self._activate_source(path, kernel, health=health, sandbox=sandbox, is_kernel=is_kernel)
        except BaseException:
            if module_id in self._active:
                await self.deactivate(module_id)
            elif sandbox is not None and not is_kernel:
                sandbox.stop_module(module_id)
            if is_kernel and not reserved:
                KERNEL_MODULES.discard(module_id)
            restored_aliases = set(loaded.manifest.aliases or {})
            if is_kernel:
                restored_aliases.update(loaded.manifest.commands)
            for alias in restored_aliases:
                key = alias.casefold()
                if key in aliases:
                    kernel.registry.register_alias(key, aliases[key])
            raise
        finally:
            self._activating.discard(module_id)

    async def _activate_source(
        self,
        path: str | Path,
        kernel: Any,
        *,
        health: Callable[[ModuleInstance], Any] | None = None,
        sandbox: Any = None,
        is_kernel: bool = False,
    ) -> ActiveModule:
        loaded = self.loader.load(path)
        from .registry import KERNEL_MODULES

        if loaded.manifest.module_id in self._active:
            raise ActivationError(f"module is already active: {loaded.manifest.module_id}")
        if loaded.bundle and is_kernel:
            raise ActivationError("SDK packages require a sandbox")
        if not is_kernel and loaded.manifest.module_id in KERNEL_MODULES:
            raise ActivationError("kernel module identity is reserved")
        panel = getattr(kernel, "panel", None)
        if not is_kernel and panel is not None:
            panel.core.graph.bind(loaded.manifest.extensions)
        if not is_kernel and sandbox is None:
            raise ActivationError("external modules require a sandbox")
        requires = [str(item) for item in (getattr(loaded.manifest, "requires", ()) or ())]
        if requires and is_kernel:
            from .deps import ensure as ensure_deps
            await ensure_deps(requires)
        if sandbox is not None:
            self._sandbox_ref = sandbox
        if not is_kernel and sandbox is not None:
            is_lazy = self._booting and not loaded.bundle
            if loaded.bundle:
                await sandbox.prepare_sdk(loaded.manifest.module_id, loaded.bundle)
            elif not is_lazy:
                try:
                    await sandbox.ensure_module_deps(loaded.manifest.module_id, loaded.source, requires)
                except Exception as exc:
                    import traceback; traceback.print_exc(); raise ActivationError(f"module dependencies failed: {loaded.manifest.module_id}") from exc
            is_persistent = bool(
                loaded.manifest.tasks
                or loaded.manifest.watchers
                or loaded.manifest.rise
                or loaded.manifest.fade
            )
            await sandbox.start_module(
                loaded.manifest.module_id,
                loaded.source,
                list(loaded.manifest.commands),
                requires=requires,
                lazy=is_lazy,
                persistent=is_persistent,
            )
            for name in loaded.manifest.commands:
                if not name or any(c.isspace() for c in name):
                    import traceback; traceback.print_exc(); raise ActivationError(f"module command is invalid: {name}")
            if panel is not None:
                panel.core.graph.bind(loaded.manifest.extensions)
            commands = self.binder.bind_sandbox(loaded, kernel)
            instance = ModuleInstance(loaded, {"__sandbox__": True}, commands)
            active = ActiveModule(loaded, instance)
            if loaded.manifest.module_id in self._active:
                import traceback; traceback.print_exc(); raise ActivationError(f"module is already active: {loaded.manifest.module_id}")
            self._active[loaded.manifest.module_id] = active
            self._bindings[loaded.manifest.module_id] = (kernel, commands, False)
            if health is not None:
                result = health(instance)
                if inspect.isawaitable(result):
                    result = await asyncio.wait_for(result, timeout=self.timeout)
                if result is False:
                    raise ActivationError("health check returned false")
            
            if self.tasks is not None and kernel.context_factory is not None:
                for task_name, task_def in (loaded.manifest.tasks or {}).items():
                    if task_def.get("autostart", False):
                        ctx = kernel.context_factory.create(loaded.manifest.module_id, None)
                        
                        async def sandbox_task_handler(c: Any=ctx, s: Any=sandbox, m: Any=loaded.manifest.module_id, t: Any=task_name) -> Any:
                            await s.call(m, t, [], {"source": "task"}, target=f"task_{t}", context=c)
                            
                        self.tasks.spawn(
                            loaded.manifest.module_id, 
                            self._run_task(task_name, task_def, sandbox_task_handler, ctx),
                            name=f"hotaru:task:sandbox:{loaded.manifest.module_id}:{task_name}"
                        )
                        
            if kernel.context_factory is not None and loaded.manifest.rise:
                rise_ctx = kernel.context_factory.create(loaded.manifest.module_id, None)
                if self._booting:
                    self._deferred_rise.append((active, lambda: self._rise_sandbox(loaded, sandbox, rise_ctx)))
                else:
                    await self._rise_sandbox(loaded, sandbox, rise_ctx)
            return active
        sec_rand = install_secure_random()
        namespace: dict[str, Any] = {
            "__name__": f"hotaru_module_{loaded.manifest.module_id}",
            "__file__": str(loaded.path),
            "random": sec_rand,
            "secrets": sec_rand,
        }
        commands: Any = None
        try:
            with module_scope(loaded.manifest.module_id):
                code = compile(loaded.source, str(loaded.path), "exec", flags=__future__.annotations.compiler_flag, dont_inherit=True)
                exec(code, namespace, namespace)
            commands = self.binder.bind(loaded, namespace, kernel, is_kernel=is_kernel)
            instance = ModuleInstance(loaded, namespace, commands)
            if health is not None:
                result = health(instance)
                if inspect.isawaitable(result):
                    with module_scope(loaded.manifest.module_id):
                        result = await asyncio.wait_for(result, timeout=self.timeout)
                if result is False:
                    raise RuntimeError("health check returned false")
            active = ActiveModule(loaded, instance)
            if loaded.manifest.module_id in self._active:
                import traceback; traceback.print_exc(); raise ActivationError(f"module is already active: {loaded.manifest.module_id}")
            self._active[loaded.manifest.module_id] = active
            self._bindings[loaded.manifest.module_id] = (kernel, commands, is_kernel)
            self._register_rehydrator(loaded.manifest.module_id, namespace)
            
            if self.tasks is not None and kernel.context_factory is not None:
                for task_name, task_def in (loaded.manifest.tasks or {}).items():
                    if task_def.get("autostart", False):
                        handler = namespace.get(f"task_{task_name}")
                        if handler and callable(handler):
                            ctx = kernel.context_factory.create(loaded.manifest.module_id, None)
                            self.tasks.spawn(
                                loaded.manifest.module_id, 
                                self._run_task(task_name, task_def, handler, ctx),
                                name=f"hotaru:task:{loaded.manifest.module_id}:{task_name}"
                            )
            if kernel.context_factory is not None and loaded.manifest.rise:
                rise_ctx = kernel.context_factory.create(loaded.manifest.module_id, None)
                if self._booting:
                    self._deferred_rise.append((active, lambda: self._rise_host(loaded, namespace, kernel, rise_ctx)))
                else:
                    await self._rise_host(loaded, namespace, kernel, rise_ctx)
            return active
        except BaseException as exc:
            if commands is not None and loaded.manifest.module_id not in self._active:
                self.binder.unbind(loaded, commands, kernel, is_kernel=is_kernel)
            if isinstance(exc, asyncio.CancelledError):
                raise
            import traceback; traceback.print_exc(); raise ActivationError(f"module activation failed: {loaded.manifest.module_id}") from exc

    async def _run_task(self, name: str, task_def: dict[str, Any], handler: Any, ctx: Any) -> None:
        interval = float(task_def.get("interval", 60.0))
        module_id = getattr(ctx, "module_id", "") if ctx is not None else ""
        failed = False
        while True:
            try:
                with module_scope(module_id):
                    result = handler(ctx)
                    if inspect.isawaitable(result):
                        await result
                failed = False
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if not failed:
                    log.error("module task failed: %s/%s: %s", module_id, name, exc, exc_info=True)
                failed = True
                await asyncio.sleep(interval)

    async def _cleanup(self, context: Any) -> None:
        if context is None:
            return
        for name in ("stop", "close"):
            method = getattr(context, name, None)
            if method is None:
                continue
            result = method()
            if inspect.isawaitable(result):
                await asyncio.wait_for(result, timeout=max(self.timeout, 15.0))
            return

    async def _cleanup_step(self, action: Callable[[], Any]) -> None:
        try:
            result = action()
            if inspect.isawaitable(result):
                task = asyncio.ensure_future(result)
                task.add_done_callback(lambda done: done.cancelled() or done.exception())
                done, _ = await asyncio.wait({task}, timeout=min(self.timeout, 2.5))
                if not done:
                    task.cancel()
                    raise asyncio.TimeoutError("module cleanup timed out")
                task.result()
        except (Exception, asyncio.CancelledError) as exc:
            log.error("module cleanup failed: %s", type(exc).__name__, exc_info=exc)

    async def deactivate(self, module_id: str, stopper: Callable[[ActiveModule], Any] | None = None, *, caller: asyncio.Task[Any] | None = None) -> bool:
        task = self._stopping.get(module_id)
        if task is asyncio.current_task():
            return True
        if task is None:
            active = self._active.get(module_id)
            if active is None:
                return False
            caller = caller or asyncio.current_task()
            task = asyncio.create_task(self._deactivate(active, stopper, caller))
            self._stopping[module_id] = task
            task.add_done_callback(lambda done: done.cancelled() or done.exception())
        return await asyncio.shield(task)

    async def _deactivate(self, active: ActiveModule, stopper: Callable[[ActiveModule], Any] | None, caller: asyncio.Task[Any] | None) -> bool:
        module_id = active.loaded.manifest.module_id
        binding = self._bindings.pop(module_id, None)
        namespace = active.context.namespace if isinstance(active.context, ModuleInstance) else {}
        sandbox = self._sandbox_ref if namespace.get("__sandbox__") else None
        try:
            if binding is not None:
                kernel, commands, is_kernel = binding
                await self._cleanup_step(lambda: self.binder.unbind(active.loaded, commands, kernel, is_kernel=is_kernel))
            tasks = self.tasks
            if tasks is not None:
                await self._cleanup_step(lambda: tasks.cancel_module(module_id, exclude=caller, timeout=self.timeout / 2))
            if binding is not None and active.loaded.manifest.fade:
                kernel = binding[0]
                if getattr(kernel, "context_factory", None) is not None:
                    async def fade() -> None:
                        context = kernel.context_factory.create(module_id, None)
                        if sandbox is not None:
                            await self._fade_sandbox(active.loaded, sandbox, context)
                        else:
                            await self._fade_host(active.loaded, namespace, context)
                    await self._cleanup_step(fade)
            if stopper is not None:
                await self._cleanup_step(lambda: stopper(active))
            cleanup = self.form_cleanup
            if cleanup is not None:
                await self._cleanup_step(lambda: cleanup(module_id))
        finally:
            if sandbox is not None:
                await self._cleanup_step(lambda: sandbox.stop_module(module_id))
            self._rehydrators.pop(module_id, None)
            self._active.pop(module_id, None)
            self._stopping.pop(module_id, None)
        return True

    def template_catalog(self, consumer: str) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {
            "hotaru/prefix": {"type": "str", "example": ".", "description_key": "kernel.config.shared_prefix"},
            "hotaru/uptime": {"type": "int", "example": 7380, "description_key": "kernel.config.shared_uptime"},
        }
        for module_id, active in self._active.items():
            for name, definition in (active.loaded.manifest.template_fields or {}).items():
                if module_id == consumer or definition["scope"] == "global" or (definition["scope"] == "shared" and consumer in definition["modules"]):
                    result[module_id + "/" + name] = {key: value for key, value in definition.items() if key not in ("scope", "modules", "provider", "value")}
        return result

    async def render_template(self, ctx: Any, key: str, values: Any, local: dict[str, Any] | None = None) -> str:
        from relay.toolkit import template_names, template_render

        config = ctx.config
        field = config.schema[key]
        if field.template_fields is None:
            raise ValueError(f"{key}: no template_fields declared")
        if not isinstance(values, dict):
            raise ValueError("Template values must be a mapping")
        data = dict(cast("dict[str, Any]", values))
        if len(data) > 64 or set(data) - set(field.template_fields):
            raise ValueError("Only declared local template values may be supplied")
        template = config.get(key)
        names = template_names(template, legacy_braces=field.legacy_braces)
        catalog = self.template_catalog(ctx.module_id)
        fields = dict(field.template_fields)
        shared = [name for name in names if "/" in name]
        for name in shared:
            if name not in catalog:
                raise ValueError(f"Template field unavailable or not exported: {name}")
            fields[name] = catalog[name]
        template_render(template, fields, {**{name: fields[name]["example"] for name in shared}, **data}, legacy_braces=field.legacy_braces)
        shared = [name for name in template_names(template, fields, legacy_braces=field.legacy_braces) if "/" in name]
        providers = {name: self._active.get(name.split("/", 1)[0]) for name in shared if not name.startswith("hotaru/")}
        stack = _template_stack.get()
        if len(stack) >= 8:
            raise ValueError("Template provider depth exceeded")
        token = _template_stack.set(stack + (ctx.module_id,))
        try:
            async def resolve() -> str:
                for name in shared:
                    if name == "hotaru/prefix":
                        data[name] = ctx.runtime.kernel.parser.prefix
                    elif name == "hotaru/uptime":
                        data[name] = ctx.uptime
                    else:
                        module_id, field_name = name.split("/", 1)
                        active = providers[name]
                        if active is None or self._active.get(module_id) is not active:
                            raise ValueError(f"Template provider inactive or changed: {module_id}")
                        definition = (active.loaded.manifest.template_fields or {})[field_name]
                        if "value" in definition:
                            data[name] = definition["value"]
                        elif module_id == ctx.module_id and local is not None and name in local:
                            data[name] = local[name]
                        else:
                            namespace = active.context.namespace
                            sandboxed = bool(namespace.get("__sandbox__"))
                            if module_id in stack or (sandboxed and module_id == ctx.module_id and local is not None):
                                raise ValueError(f"Template provider cycle: {name}")
                            producer = ctx.runtime.context_factory.create(module_id, None)
                            target = "template_" + definition["provider"]
                            if sandboxed:
                                data[name] = await self._sandbox_ref.call(module_id, target, [], {"source": "template"}, target=target, context=producer)
                            else:
                                with module_scope(module_id):
                                    data[name] = await namespace[target](producer)
                        if self._active.get(module_id) is not active:
                            raise ValueError(f"Template provider changed during rendering: {module_id}")
                return template_render(template, fields, data, legacy_braces=field.legacy_braces)
            return await asyncio.wait_for(resolve(), timeout=2.0)
        finally:
            _template_stack.reset(token)

    def get(self, module_id: str) -> ActiveModule | None:
        return self._active.get(module_id)

    def items(self) -> tuple[ActiveModule, ...]:
        return tuple(self._active.values())

    def keys(self) -> tuple[str, ...]:
        return tuple(self._active.keys())

    def __iter__(self) -> Any:
        return iter(self._active.keys())

    def __contains__(self, module_id: str) -> bool:
        return module_id in self._active
