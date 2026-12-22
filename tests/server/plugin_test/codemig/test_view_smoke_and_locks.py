"""视图函数可调用性冒烟测试（防 ImportError / NameError 回归）。

背景：强化扫描上线时 _do_enhanced_rescan 引用了 generate_project_agent_response
但忘了加 import —— py_compile 与「import 模块成功」都发现不了，只有线程真正
执行到那一行才抛 NameError（生产上表现为容器孤儿 + 前端轮询两小时超时）。

本测试在每个 Flask view 函数上做两层检查：
  1. 函数对象存在且可调用（import 期就炸的函数根本收集不到）；
  2. 编译函数体的 bytecode，断言其全局名字引用（co_names 中属于
     "模块级名字" 的部分）都能在模块命名空间解析到 —— 这能拦住
     「函数体里用了没 import 的名字」这类运行期才炸的错误。

方法：递归遍历函数的 code object（含内嵌函数），收集 co_names +
co_varnames 之外的 LOAD_GLOBAL 名字，与模块 globals 求差集；
排除 Python 内建与显式豁免名单（property 对象 / 动态 getattr 等）。
"""
import builtins
import dis
import inspect
import types

import pytest

from plugin.codemig.codemig_task_manager import views
from plugin.codemig.ai_assistant import query_ai_handler


# 动态解析、不在模块 globals 的名字豁免清单（例如被 mock patch 的目标、
# setuptools 注入的 __wrapped__ 等）。新增豁免需注明原因。
_EXEMPT = {
    "__builtins__", "__annotations__", "__class__", "__module__",
    "__qualname__", "__doc__", "__name__", "__file__", "__package__",
    "__spec__", "__loader__", "__cached__", "__path__", "__code__",
}


def _iter_code_objects(code: types.CodeType):
    """递归产出 code object 及其所有内嵌 code object。"""
    yield code
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            yield from _iter_code_objects(const)


def _unresolved_globals(func, module_globals):
    """返回 func（含闭包内嵌函数）中解析不到的全局名字引用集合。

    只看 LOAD_GLOBAL 指令（dis 逐指令区分），LOAD_ATTR 的属性名
    （LOGGER.info / conn.commit 等）不计入——否则全是误报。
    函数体内的局部 import（def 内 from x import y）解析到的是运行期
    名字，同样从可见集合中排除。
    """
    visible = set(module_globals) | set(builtins.__dict__) | _EXEMPT
    if func.__closure__:
        for cell in func.__closure__:
            try:
                visible.add(cell.cell_contents.__name__)
            except (ValueError, AttributeError):
                pass
    # 收集所有内嵌 code 的局部 import 名字（def 内 from x import y）
    for code in _iter_code_objects(func.__code__):
        for ins in dis.get_instructions(code):
            if ins.opname == "IMPORT_FROM":
                visible.add(ins.argval)
    unresolved = set()
    for code in _iter_code_objects(func.__code__):
        for ins in dis.get_instructions(code):
            if ins.opname == "LOAD_GLOBAL":
                name = ins.argval
                # py3.11+ LOAD_GLOBAL argval 是 (name,) / (None, name) 形式的修正对
                if isinstance(name, tuple):
                    name = name[0] or name[1]
                if name and name not in visible:
                    unresolved.add(name)
    return unresolved


def _all_functions(module):
    """收集模块命名空间里"本模块定义"的 Python 函数。

    从其它模块 import 进来的函数（__module__ != module.__name__）跳过——
    它们已由各自定义模块的检查覆盖（否则用宿主模块 globals 检查会全误报）。
    """
    for name, obj in vars(module).items():
        if name.startswith("__"):
            continue
        if inspect.isfunction(obj) and getattr(obj, "__module__", None) == module.__name__:
            yield name, obj


class TestViewHandlersSmoke:
    """所有 Flask view / 后台线程 target 必须可解析其全部全局引用。"""

    def test_views_module_functions_resolvable(self):
        failures = []
        for name, func in _all_functions(views):
            unresolved = _unresolved_globals(func, vars(views))
            if unresolved:
                failures.append(f"views.{name}: {sorted(unresolved)}")
        assert not failures, (
            "以下函数引用了未定义的全局名字（运行时会抛 NameError）:\n"
            + "\n".join(failures)
        )

    def test_query_ai_handler_functions_resolvable(self):
        failures = []
        for name, func in _all_functions(query_ai_handler):
            unresolved = _unresolved_globals(func, vars(query_ai_handler))
            if unresolved:
                failures.append(f"query_ai_handler.{name}: {sorted(unresolved)}")
        assert not failures, (
            "以下函数引用了未定义的全局名字（运行时会抛 NameError）:\n"
            + "\n".join(failures)
        )

    def test_enhanced_scan_routes_registered(self):
        """强化扫描三条路由必须注册在 codemig_task_bp 上。"""
        # Flask blueprint 的 deferred_functions 在注册到 app 后才能拿到完整
        # rule 表；这里用 app 注册方式验证
        from flask import Flask
        app = Flask(__name__)
        app.register_blueprint(views.codemig_task_bp)
        rules = {str(r) for r in app.url_map.iter_rules()}
        for path in ("/task/enhanced_rescan",
                     "/task/enhanced_rescan_status",
                     "/task/enhanced_rescan_log"):
            assert path in rules, f"路由未注册: {path}"

    def test_migrate_lock_lifecycle(self):
        """迁移锁 acquire/release 幂等性与互斥性（防 #1 类回归的行为级验证）。"""
        user, dir_id, uuid1, uuid2 = "u_test", 999, "req-1", "req-2"
        try:
            assert query_ai_handler._try_acquire_migrate_lock(user, dir_id,
                                                              'project_migrate', uuid1)
            # 第二次 acquire 必须失败（互斥）
            assert not query_ai_handler._try_acquire_migrate_lock(user, dir_id,
                                                                  'ut_test', uuid2)
            # 幂等释放：只有持锁的 uuid1 能释放
            query_ai_handler._release_migrate_lock(user, dir_id, uuid2)
            assert query_ai_handler._is_migrate_stage_running(user, dir_id) is not None
            query_ai_handler._release_migrate_lock(user, dir_id, uuid1)
            assert query_ai_handler._is_migrate_stage_running(user, dir_id) is None
            # 重复释放 no-op
            query_ai_handler._release_migrate_lock(user, dir_id, uuid1)
            assert query_ai_handler._is_migrate_stage_running(user, dir_id) is None
        finally:
            query_ai_handler._release_migrate_lock(user, dir_id, uuid1)
            query_ai_handler._release_migrate_lock(user, dir_id, uuid2)

    def test_lock_guarded_stream_releases_on_close(self):
        """_lock_guarded_project_stream 在流耗尽与提前关闭（GeneratorExit）时都释放锁。"""
        user, dir_id, uuid = "u_stream", 998, "req-stream"

        def fake_gen():
            yield "a"
            yield "b"

        # 正常耗尽
        wrapped = query_ai_handler._lock_guarded_project_stream(
            fake_gen(), user, dir_id, uuid)
        assert query_ai_handler._is_migrate_stage_running(user, dir_id) is None  # 未 acquire，release 是 no-op
        assert list(wrapped) == ["a", "b"]

        # 提前关闭（模拟客户端断开）
        assert query_ai_handler._try_acquire_migrate_lock(user, dir_id,
                                                          'project_migrate', uuid)
        wrapped = query_ai_handler._lock_guarded_project_stream(
            fake_gen(), user, dir_id, uuid)
        next(wrapped)
        wrapped.close()  # GeneratorExit → finally → release
        assert query_ai_handler._is_migrate_stage_running(user, dir_id) is None

    def test_validate_dir_id(self):
        ok, v, err = views._validate_dir_id(12)
        assert ok and v == 12 and err is None
        ok, v, err = views._validate_dir_id("34")
        assert ok and v == 34
        for bad in (None, 0, -1, "abc", "../../etc", 1.5):
            ok, v, err = views._validate_dir_id(bad)
            assert not ok, f"dir_id={bad!r} 应被拒绝"
            assert v is None and err

    def test_validate_dir_id_rejects_float(self):
        """float 1.5 int() 可转但语义非法——显式拒绝非整型。"""
        ok, v, err = views._validate_dir_id(1.5)
        assert not ok
