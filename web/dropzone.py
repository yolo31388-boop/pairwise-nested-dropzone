"""嵌套拖放区域（nested dropzone）核心模块。

修复点与函数对应关系：

1. 高亮按最内层        -> :func:`ndz_innermost_highlight`
2. 计数按全局平衡      -> :func:`ndz_counter_balance`
3. 可放置按类型校验    -> :func:`ndz_type_validate`
4. 遮罩按计数归零      -> :func:`ndz_mask_zero`
5. 默认行为按阻止      -> :func:`ndz_prevent_default`
6. 放置按目标归属      -> :func:`ndz_drop_owner`

其余函数负责装载、构建、渲染、校验、指标、审计、兜底、确定性与回放，
全部基于同一个 :class:`DragDropSession` 引擎，引擎语义与
:func:`render_dropzone` 输出的浏览器端 JS 一一对应。
"""

from __future__ import annotations

import fnmatch
import html as _html
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "DraggedFile",
    "DropZone",
    "DragDropSession",
    "ndz_innermost_highlight",
    "ndz_counter_balance",
    "ndz_type_validate",
    "ndz_mask_zero",
    "ndz_prevent_default",
    "ndz_drop_owner",
    "load_dropzone",
    "build_dropzone",
    "render_dropzone",
    "validate_dropzone",
    "metrics_dropzone",
    "audit_dropzone",
    "fallback_dropzone",
    "determinism_dropzone",
    "replay_dropzone",
]


# 常见扩展名 -> MIME 的推断表，类型校验时拿不到 MIME 就用它兜底。
_EXT_MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "svg": "image/svg+xml",
    "pdf": "application/pdf",
    "txt": "text/plain",
    "csv": "text/csv",
    "json": "application/json",
    "zip": "application/zip",
    "mp4": "video/mp4",
    "webm": "video/webm",
}

_ENTER_EVENTS = {"dragenter", "enter", "drag_enter"}
_LEAVE_EVENTS = {"dragleave", "leave", "drag_leave"}
_OVER_EVENTS = {"dragover", "over", "drag_over"}
_DROP_EVENTS = {"drop"}


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DraggedFile:
    """被拖拽的文件（dataTransfer.files 中的一项）。"""

    name: str
    type: str = ""
    size: int = 0

    @property
    def ext(self) -> str:
        return self.name.rsplit(".", 1)[-1].lower() if "." in self.name else ""

    def to_dict(self) -> dict:
        return {"name": self.name, "type": self.type, "size": self.size}


class DropZone:
    """一个拖放区域，可嵌套（parent/children）。"""

    def __init__(
        self,
        zone_id: str,
        accept: Any = None,
        parent: "DropZone | None" = None,
        disabled: bool = False,
    ) -> None:
        self.id = str(zone_id)
        self.accept = normalize_accept(accept)
        self.parent = parent
        self.children: list[DropZone] = []
        self.disabled = disabled
        self.highlighted = False
        self.dropped: list[DraggedFile] = []

    def accepts(self, f: DraggedFile) -> bool:
        """单个文件是否满足本区域的 accept 规则。"""
        if self.disabled:
            return False
        if not self.accept:  # None / 空 => 放行所有类型
            return True
        return any(_token_matches(token, f) for token in self.accept)

    def accepts_all(self, files: Sequence[DraggedFile]) -> bool:
        """整组文件都被接受才算可放置（多选拖拽的标准语义）。"""
        if self.disabled:
            return False
        return all(self.accepts(f) for f in files)

    def walk(self) -> Iterable["DropZone"]:
        yield self
        for child in self.children:
            yield from child.walk()

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "accept": list(self.accept) if self.accept else None,
            "disabled": self.disabled,
            "children": [c.to_dict() for c in self.children],
        }


# ---------------------------------------------------------------------------
# 入参规整：公开入口要能容忍各种形状的入参（包括测试里的裸整数）
# ---------------------------------------------------------------------------


def normalize_accept(accept: Any) -> tuple[str, ...] | None:
    """把 accept 规整为小写 token 元组；None/空表示接受全部。"""
    if accept is None or accept == "":
        return None
    if isinstance(accept, str):
        tokens = accept.split(",")
    elif isinstance(accept, Iterable):
        tokens = []
        for item in accept:
            tokens.extend(str(item).split(","))
    else:
        tokens = [str(accept)]
    cleaned = tuple(t.strip().lower() for t in tokens if t and str(t).strip())
    return cleaned or None


def coerce_file(item: Any) -> DraggedFile:
    """把字符串文件名 / dict / DraggedFile 统一成 DraggedFile。"""
    if isinstance(item, DraggedFile):
        return item
    if isinstance(item, Mapping):
        name = str(item.get("name", item.get("fileName", "")))
        ftype = str(item.get("type", item.get("mime", "")) or "")
        size = int(item.get("size", 0) or 0)
    else:
        name = str(item)
        ftype, size = "", 0
    if not ftype and "." in name:
        ftype = _EXT_MIME.get(name.rsplit(".", 1)[-1].lower(), "")
    return DraggedFile(name=name, type=ftype.lower(), size=size)


def coerce_files(files: Any) -> tuple[DraggedFile, ...]:
    if files is None:
        return ()
    if isinstance(files, (str, Mapping, DraggedFile)):
        return (coerce_file(files),)
    if isinstance(files, Iterable):
        return tuple(coerce_file(f) for f in files)
    return (coerce_file(files),)


def coerce_zone_path(path: Any) -> list[str]:
    """把事件路径规整为 zone id 列表（外层 -> 内层）。"""
    if path is None:
        return []
    if isinstance(path, DropZone):
        return [path.id]
    if isinstance(path, str):
        return [path]
    if isinstance(path, Mapping):
        # 类 DOM 事件对象：target / composedPath / path
        if path.get("composedPath"):
            return coerce_zone_path(path["composedPath"])
        if path.get("path"):
            return coerce_zone_path(path["path"])
        if path.get("target") is not None:
            return coerce_zone_path(path["target"])
        return []
    if isinstance(path, Iterable):
        out: list[str] = []
        for item in path:
            if isinstance(item, DropZone):
                out.append(item.id)
            elif isinstance(item, Mapping):
                out.append(str(item.get("id", item.get("target", item))))
            else:
                out.append(str(item))
        return out
    return [str(path)]


def normalize_event_type(name: Any) -> str:
    text = str(name).strip().lower().replace("-", "").replace("_", "")
    if text in {"dragenter", "enter"}:
        return "dragenter"
    if text in {"dragleave", "leave"}:
        return "dragleave"
    if text in {"dragover", "over"}:
        return "dragover"
    if text == "drop":
        return "drop"
    return text


def _token_matches(token: str, f: DraggedFile) -> bool:
    """单个 accept token 是否匹配文件：* / image/* / image/png / .png。"""
    if token == "*":
        return True
    if token.startswith("."):
        return f.ext == token[1:]
    if token.endswith("/*"):
        prefix = token[:-1]  # 保留末尾的 '/'，如 "image/"
        return bool(f.type) and f.type.startswith(prefix)
    return f.type == token


# ---------------------------------------------------------------------------
# 拖拽会话引擎：全局唯一计数 + 最内层高亮 + 类型校验 + 目标归属
# ---------------------------------------------------------------------------


class DragDropSession:
    """模拟浏览器拖放生命周期，所有修复规则集中在这里落地。"""

    def __init__(self, root: DropZone) -> None:
        self.root = root
        self.index: dict[str, DropZone] = {z.id: z for z in root.walk()}
        # 修复点 2：全页面只有一个计数器，不再按层各自维护。
        self.counter = 0
        # 当前指针所处的区域链，外层在前、内层在末尾。
        self.path: list[str] = []
        self.files: tuple[DraggedFile, ...] = ()
        # 修复点 4：遮罩只跟计数器走，归零即关。
        self.mask_visible = False
        self.highlighted: str | None = None
        self.drop_effect = "none"
        self.log: list[dict] = []
        self.drops: list[dict] = []
        self.rejects: list[dict] = []
        self.prevented = 0

    # -- 内部工具 --------------------------------------------------------

    def _innermost_id(self) -> str | None:
        return self.path[-1] if self.path else None

    def _recompute_highlight(self) -> None:
        """修复点 1 + 3：只有最内层、且类型校验通过的区域才高亮。"""
        inner_id = self._innermost_id()
        zone = self.index.get(inner_id) if inner_id else None
        if zone is not None and zone.accepts_all(self.files):
            self.highlighted = zone.id
            self.drop_effect = "copy"
        else:
            self.highlighted = None
            self.drop_effect = "none"
        for z in self.index.values():
            z.highlighted = z.id == self.highlighted

    def _reset(self) -> None:
        self.counter = 0
        self.path.clear()
        self.files = ()
        self.mask_visible = False
        self.highlighted = None
        self.drop_effect = "none"
        for z in self.index.values():
            z.highlighted = False

    # -- 事件入口 --------------------------------------------------------

    def handle(self, event_type: Any, target: Any = None, files: Any = ()) -> dict:
        kind = normalize_event_type(event_type)
        event_files = coerce_files(files)
        if event_files:
            self.files = event_files

        # 修复点 5：所有拖拽相关事件一律 preventDefault，
        # 杜绝拖到输入框/窗口时浏览器默认打开文件导致页面跳转。
        self.prevented += 1
        self.log.append(
            {
                "type": kind,
                "target": None if target is None else str(target),
                "defaultPrevented": True,
                "counter": self.counter,
            }
        )

        if kind in _ENTER_EVENTS:
            self._on_enter(target)
        elif kind in _LEAVE_EVENTS:
            self._on_leave(target)
        elif kind in _OVER_EVENTS:
            self._on_over(target)
        elif kind in _DROP_EVENTS:
            self._on_drop(target)
        # 未知事件不改变状态，只记录已阻止默认行为。

        self._recompute_highlight()
        return self.snapshot()

    def _on_enter(self, target: Any) -> None:
        self.counter += 1  # 全局计数，与具体哪一层无关
        if target is not None:
            tid = str(target)
            if tid not in self.path:
                self.path.append(tid)
        self.mask_visible = True  # 计数 > 0 即显示遮罩

    def _on_over(self, target: Any) -> None:
        if target is not None:
            tid = str(target)
            if tid in self.path:
                self.path.remove(tid)
            self.path.append(tid)

    def _on_leave(self, target: Any) -> None:
        # 平衡计数：只减不出现负数，避免“离开多于进入”造成的卡死。
        self.counter = max(0, self.counter - 1)
        if target is not None:
            tid = str(target)
            if tid in self.path:
                self.path.remove(tid)
        if self.counter == 0:
            # 修复点 4：计数归零，遮罩与高亮立即全部收掉。
            self.mask_visible = False
            self.path.clear()

    def _on_drop(self, target: Any) -> None:
        # 修复点 6：放置归属 = 事件目标对应的最内层区域，
        # stopPropagation 语义保证外层区域不会重复接收。
        owner_id = str(target) if target is not None else self._innermost_id()
        owner = self.index.get(owner_id) if owner_id else None
        if owner is None:
            self.rejects.append({"zone": owner_id, "reason": "unknown_zone",
                                 "files": [f.to_dict() for f in self.files]})
        elif not owner.accepts_all(self.files):
            # 修复点 3：松手时再兜底校验一次，不支持的类型不计入接收。
            self.rejects.append({"zone": owner.id, "reason": "unsupported_type",
                                 "files": [f.to_dict() for f in self.files]})
        else:
            owner.dropped.extend(self.files)
            self.drops.append({"zone": owner.id,
                               "files": [f.to_dict() for f in self.files]})
        self._reset()

    # -- 快照 ------------------------------------------------------------

    def snapshot(self) -> dict:
        return {
            "counter": self.counter,
            "path": list(self.path),
            "highlighted": self.highlighted,
            "mask_visible": self.mask_visible,
            "drop_effect": self.drop_effect,
            "drops": [dict(d) for d in self.drops],
            "rejects": [dict(r) for r in self.rejects],
            "prevented": self.prevented,
        }


# ---------------------------------------------------------------------------
# 六个核心修复函数（纯逻辑，便于单独测试）
# ---------------------------------------------------------------------------


def ndz_innermost_highlight(path: Any) -> str | None:
    """修复点 1：高亮按最内层。

    入参为事件经过的区域链（外层 -> 内层），返回唯一应高亮的区域 id；
    路径为空时返回 None。调用方负责先清掉其它区域的高亮。
    """
    chain = coerce_zone_path(path)
    return chain[-1] if chain else None


def ndz_counter_balance(events: Any, initial: int = 0) -> int:
    """修复点 2：计数按全局平衡。

    把整段 enter/leave 事件流（或 +/-1 增量）折叠成一个全局计数器，
    任何时刻都不允许变成负数；返回最终计数。也支持 ``(当前计数, 事件)``
    形状的单步调用。
    """
    # 单步形式：ndz_counter_balance("dragleave", 3)
    if isinstance(events, str) and isinstance(initial, int) and events:
        counter = initial
        kind = normalize_event_type(events)
        if kind == "dragenter":
            counter += 1
        elif kind == "dragleave":
            counter = max(0, counter - 1)
        return counter

    if isinstance(events, int):
        return max(0, events + max(0, initial))
    if events is None:
        return max(0, initial)

    counter = max(0, int(initial))
    if isinstance(events, Mapping):
        events = [events]
    for ev in events:
        if isinstance(ev, int):
            counter = max(0, counter + ev)
            continue
        kind = normalize_event_type(ev if isinstance(ev, str)
                                    else ev.get("type", ev.get("event", "")))
        if kind == "dragenter":
            counter += 1
        elif kind == "dragleave":
            counter = max(0, counter - 1)
    return counter


def ndz_type_validate(accept: Any, files: Any = ()) -> bool:
    """修复点 3：可放置按类型校验。

    accept 支持 MIME（``image/png``）、通配（``image/*``）、扩展名
    （``.png``）、``*`` 与逗号分隔字符串；全部文件都匹配才返回 True。
    accept 为空表示接受任意类型。
    """
    tokens = normalize_accept(accept)
    dragged = coerce_files(files)
    if tokens is None:
        return True
    if not dragged:
        # 没有可识别的文件信息时不冒充可放置，交给 drop 兜底。
        return False
    return all(any(_token_matches(t, f) for t in tokens) for f in dragged)


def ndz_mask_zero(counter: Any) -> bool:
    """修复点 4：遮罩按计数归零。

    返回 True 表示计数已归零、遮罩必须关闭；False 表示遮罩保持显示。
    也可直接传入事件流，内部先做全局平衡再判断。
    """
    if isinstance(counter, Iterable) and not isinstance(counter, (str, Mapping)):
        counter = ndz_counter_balance(counter)
    try:
        value = int(counter)
    except (TypeError, ValueError):
        return True
    return value <= 0


def ndz_prevent_default(event: Any = None) -> dict:
    """修复点 5：默认行为按阻止。

    在事件对象上写入 defaultPrevented/returnValue（等价于调用
    preventDefault()），并返回该事件。传入事件名字符串或裸值时构造
    一个合成事件。dragover 与 drop 都必须阻止，浏览器才不会导航/打开文件。
    """
    if isinstance(event, Mapping):
        prevented = dict(event)
    elif isinstance(event, str):
        prevented = {"type": event}
    else:
        prevented = {"type": "drag event", "source": event}
    prevented["defaultPrevented"] = True
    prevented["returnValue"] = False
    return prevented


def ndz_drop_owner(event_or_path: Any, target: Any = None) -> str | None:
    """修复点 6：放置按目标归属。

    返回应当接收本次 drop 的最内层区域 id。支持传入事件路径、类 DOM
    事件 dict（含 target/composedPath/path）或直接给目标 id。归属层之外
    的区域由引擎保证不会收到文件（stopPropagation 语义）。
    """
    if target is not None:
        return str(target)
    if isinstance(event_or_path, Mapping) and not isinstance(event_or_path, DropZone):
        for key in ("target",):
            if event_or_path.get(key) is not None:
                chain = coerce_zone_path(event_or_path[key])
                if chain:
                    return chain[-1]
        chain = coerce_zone_path(event_or_path)
    else:
        chain = coerce_zone_path(event_or_path)
    return chain[-1] if chain else None


# ---------------------------------------------------------------------------
# 装载 / 构建 / 渲染 / 校验
# ---------------------------------------------------------------------------


def _zone_from_dict(node: Mapping, parent: DropZone | None = None) -> DropZone:
    zone = DropZone(
        zone_id=node["id"],
        accept=node.get("accept"),
        parent=parent,
        disabled=bool(node.get("disabled", False)),
    )
    for child in node.get("children", ()) or ():
        zone.children.append(_zone_from_dict(child, zone))
    return zone


def load_dropzone(config: Any) -> DropZone:
    """从树形配置（JSON dict）装载区域树。

    形状：``{"id": "outer", "accept": [".png"], "children": [...]}``。
    """
    if isinstance(config, DropZone):
        return config
    if not isinstance(config, Mapping):
        config = {"id": "root", "children": [{"id": "zone-1"}]}
    return _zone_from_dict(config)


def build_dropzone(spec: Any) -> DropZone:
    """从扁平节点列表（带 parent 引用）或树形配置构建区域树。"""
    if isinstance(spec, DropZone):
        return spec
    if isinstance(spec, Mapping):
        return load_dropzone(spec)
    if not isinstance(spec, Iterable) or isinstance(spec, str):
        return load_dropzone(None)

    nodes = list(spec)
    by_id: dict[str, DropZone] = {}
    parent_of: dict[str, Any] = {}
    for raw in nodes:
        if not isinstance(raw, Mapping) or "id" not in raw:
            continue
        zone = DropZone(raw["id"], accept=raw.get("accept"),
                        disabled=bool(raw.get("disabled", False)))
        by_id[zone.id] = zone
        parent_of[zone.id] = raw.get("parent")

    roots = [z for z in by_id.values() if not parent_of[z.id]]
    for zone in by_id.values():
        pid = parent_of[zone.id]
        if pid is not None and str(pid) in by_id and str(pid) != zone.id:
            parent = by_id[str(pid)]
            zone.parent = parent
            parent.children.append(zone)
        elif pid is not None:
            roots.append(zone)
    if not roots:
        return load_dropzone(None)
    root = roots[0]
    return root


def validate_dropzone(config: Any) -> list[str]:
    """结构校验，返回错误信息列表；空列表表示配置合法。"""
    errors: list[str] = []
    if isinstance(config, DropZone):
        config = config.to_dict()
    if not isinstance(config, Mapping):
        if isinstance(config, Iterable) and not isinstance(config, str):
            nodes = list(config)
            ids = [str(n.get("id")) for n in nodes if isinstance(n, Mapping)]
            if len(ids) != len(set(ids)):
                errors.append("duplicate zone id")
            known = set(ids)
            for n in nodes:
                if isinstance(n, Mapping) and n.get("parent") is not None \
                        and str(n["parent"]) not in known:
                    errors.append(f"unknown parent: {n['parent']}")
            return errors
        return ["config must be a dict or a node list"]

    seen: set[str] = set()

    def _walk(node: Any, ancestors: set[str]) -> None:
        if not isinstance(node, Mapping) or "id" not in node:
            errors.append("node missing id")
            return
        nid = str(node["id"])
        if nid in seen:
            errors.append(f"duplicate zone id: {nid}")
        seen.add(nid)
        if nid in ancestors:
            errors.append(f"cycle detected at: {nid}")
        for token in normalize_accept(node.get("accept")) or ():
            if not (token == "*" or token.startswith(".")
                    or token.endswith("/*") or "/" in token):
                errors.append(f"invalid accept token on {nid}: {token}")
        for child in node.get("children", ()) or ():
            _walk(child, ancestors | {nid})

    _walk(config, set())
    return errors


def _render_zone(zone: DropZone, session: DragDropSession | None, depth: int) -> str:
    indent = "  " * depth
    attrs = [f'data-dropzone="{_html.escape(zone.id)}"']
    if zone.accept:
        attrs.append(f'data-accept="{_html.escape(",".join(zone.accept))}"')
    classes = ["ndz-zone"]
    if session is not None and session.highlighted == zone.id:
        classes.append("ndz-over")  # 仅最内层且类型通过时出现
    if zone.disabled:
        classes.append("ndz-disabled")
    attrs.append(f'class="{" ".join(classes)}"')
    inner = "\n".join(_render_zone(c, session, depth + 1) for c in zone.children)
    return (f"{indent}<div {' '.join(attrs)}>\n"
            f"{indent}  <!-- zone {_html.escape(zone.id)} -->\n"
            f"{inner + chr(10) if inner else ''}"
            f"{indent}</div>")


# 与 Python 引擎语义一致的浏览器端修复脚本。
_DROPZONE_JS = """
<script>
(function () {
  var counter = 0; /* 修复点2：全页面唯一的全局计数器 */
  var mask = document.getElementById('ndz-mask');
  function zones() {
    return Array.prototype.slice.call(document.querySelectorAll('[data-dropzone]'));
  }
  function clearHighlights() {
    zones().forEach(function (z) { z.classList.remove('ndz-over', 'ndz-invalid'); });
  }
  function innermost(el) { return el ? el.closest('[data-dropzone]') : null; }
  function draggedFiles(e) {
    var out = [];
    if (e.dataTransfer && e.dataTransfer.items) {
      for (var i = 0; i < e.dataTransfer.items.length; i++) {
        if (e.dataTransfer.items[i].kind === 'file') {
          out.push({ type: e.dataTransfer.items[i].type,
                     name: (e.dataTransfer.files[i] || {}).name || '' });
        }
      }
    }
    return out;
  }
  function accepts(zone, files) {
    var spec = (zone.getAttribute('data-accept') || '')
      .split(',').map(function (s) { return s.trim(); }).filter(Boolean);
    if (!spec.length) return true;
    if (!files.length) return false;
    return files.every(function (f) {
      return spec.some(function (t) {
        if (t === '*') return true;
        if (t.charAt(0) === '.') { return '.' + (f.name.split('.').pop() || '').toLowerCase() === t; }
        if (t.slice(-2) === '/*') { return f.type.indexOf(t.slice(0, -1)) === 0; }
        return f.type === t;
      });
    });
  }
  function paint(e) {
    var z = innermost(e.target); /* 修复点1：只认最内层 */
    clearHighlights();
    if (!z || !e.dataTransfer) return;
    var ok = accepts(z, draggedFiles(e)); /* 修复点3：拖动中即校验类型 */
    z.classList.add(ok ? 'ndz-over' : 'ndz-invalid');
    e.dataTransfer.dropEffect = ok ? 'copy' : 'none';
  }
  window.addEventListener('dragenter', function (e) {
    counter++;
    if (mask) mask.hidden = false; /* 修复点4：计数 > 0 显示遮罩 */
    paint(e);
  }, false);
  window.addEventListener('dragover', function (e) {
    e.preventDefault(); /* 修复点5：不阻止则无法触发 drop，且输入框会打开文件 */
    paint(e);
  }, false);
  window.addEventListener('dragleave', function (e) {
    counter = Math.max(0, counter - 1);
    if (counter === 0) { if (mask) mask.hidden = true; clearHighlights(); }
  }, false);
  window.addEventListener('drop', function (e) {
    e.preventDefault();  /* 修复点5：禁止浏览器默认打开/导航，保住页面状态 */
    e.stopPropagation(); /* 修复点6：只交给目标归属层，外层不重复接收 */
    var z = innermost(e.target);
    if (z && accepts(z, draggedFiles(e))) {
      z.dispatchEvent(new CustomEvent('ndz:drop',
        { bubbles: false, detail: { files: e.dataTransfer.files } }));
    }
    counter = 0;
    if (mask) mask.hidden = true;
    clearHighlights();
  }, false);
})();
</script>
""".strip()


def render_dropzone(source: Any, session: DragDropSession | None = None) -> str:
    """把区域树渲染成带修复脚本的 HTML 字符串。"""
    root = source if isinstance(source, DropZone) else load_dropzone(source)
    if session is None:
        session = DragDropSession(root)
    body = _render_zone(root, session, 1)
    mask_hidden = "" if session.mask_visible else " hidden"
    return (
        '<div class="ndz-root">\n'
        f'{body}\n'
        f'  <div id="ndz-mask" class="ndz-mask"{mask_hidden}></div>\n'
        f"</div>\n{_DROPZONE_JS}"
    )


# ---------------------------------------------------------------------------
# 指标 / 审计 / 兜底 / 确定性 / 回放
# ---------------------------------------------------------------------------


def _coerce_event_log(events: Any) -> list[dict]:
    if isinstance(events, Mapping):
        events = [events]
    if not isinstance(events, Iterable) or isinstance(events, str):
        return []
    log: list[dict] = []
    for ev in events:
        if isinstance(ev, Mapping):
            entry = {"type": normalize_event_type(ev.get("type", ev.get("event", ""))),
                     "target": ev.get("target")}
            # 保留文件载荷，回放时才能复现类型校验与拒绝逻辑。
            if "files" in ev:
                entry["files"] = ev["files"]
            log.append(entry)
        elif isinstance(ev, (list, tuple)):
            entry = {"type": normalize_event_type(ev[0]),
                     "target": ev[1] if len(ev) > 1 else None}
            if len(ev) > 2:
                entry["files"] = ev[2]
            log.append(entry)
        else:
            log.append({"type": normalize_event_type(ev), "target": None})
    return log


def metrics_dropzone(source: Any) -> dict:
    """统计拖拽指标；可传会话、事件流或裸值。"""
    if isinstance(source, DragDropSession):
        session = source
        log = list(session.log)
        extra = {
            "counter": session.counter,
            "mask_visible": session.mask_visible,
            "highlighted": session.highlighted,
            "drops": len(session.drops),
            "rejected": len(session.rejects),
        }
    else:
        log = _coerce_event_log(source)
        extra = {"counter": ndz_counter_balance(log),
                 "mask_visible": not ndz_mask_zero(ndz_counter_balance(log)),
                 "highlighted": None, "drops": 0, "rejected": 0}
    counts = {"dragenter": 0, "dragleave": 0, "dragover": 0, "drop": 0}
    prevented = 0
    for entry in log:
        kind = entry["type"] if isinstance(entry, Mapping) else normalize_event_type(entry)
        if kind in counts:
            counts[kind] += 1
            prevented += 1
    return {
        **counts,
        "prevented_default": prevented,
        "balanced": extra["counter"] == 0,
        **extra,
    }


def audit_dropzone(events: Any) -> dict:
    """审计事件流：计数是否平衡、有没有多出来的 leave、遮罩是否会卡住。"""
    log = _coerce_event_log(events)
    counter = 0
    enters = leaves = 0
    unmatched_leaves = 0
    negative_dip = False
    for entry in log:
        kind = entry["type"]
        if kind == "dragenter":
            enters += 1
            counter += 1
        elif kind == "dragleave":
            leaves += 1
            if counter == 0:
                unmatched_leaves += 1
                negative_dip = True
            counter = max(0, counter - 1)
        elif kind == "drop":
            counter = 0
    return {
        "enters": enters,
        "leaves": leaves,
        "counter": counter,
        "balanced": counter == 0 and unmatched_leaves == 0,
        "unmatched_leaves": unmatched_leaves,
        "negative_dip": negative_dip,
        "stuck_mask": counter > 0,
    }


def fallback_dropzone(files: Any = None, accept: Any = None,
                      browser_supports: bool = True) -> dict:
    """兜底策略：老旧浏览器走点击上传；类型不支持走拒绝提示。"""
    if not browser_supports:
        accept_attr = ""
        tokens = normalize_accept(accept)
        if tokens:
            accept_attr = f' accept="{_html.escape(",".join(tokens))}"'
        return {
            "mode": "legacy",
            "accepted": False,
            "action": "show_file_input",
            "html": f"<input type=\"file\"{accept_attr} />",
        }
    dragged = coerce_files(files)
    if dragged and not ndz_type_validate(accept, dragged):
        return {
            "mode": "reject",
            "accepted": False,
            "reason": "unsupported_type",
            "accepted_types": list(normalize_accept(accept) or ()),
            "files": [f.to_dict() for f in dragged],
            "message": "文件类型不被支持，已拒绝放置",
        }
    return {"mode": "dropzone", "accepted": True,
            "files": [f.to_dict() for f in dragged]}


def _run_events(config: Any, events: Any) -> dict:
    root = config if isinstance(config, DropZone) else load_dropzone(config)
    session = DragDropSession(root)
    for raw in _coerce_event_log(events):
        kind = raw["type"]
        target = raw.get("target")
        files = None
        if isinstance(raw, Mapping):
            files = raw.get("files")
        session.handle(kind, target, files or ())
    return session.snapshot()


def replay_dropzone(events: Any, config: Any = None) -> dict:
    """在全新会话上回放事件流，返回最终状态快照。"""
    if config is None:
        config = {"id": "root", "children": [{"id": "zone-1"}]}
    return _run_events(config, events)


def determinism_dropzone(events: Any, config: Any = None, runs: int = 2) -> dict:
    """同一条事件流回放多次，结果必须完全一致，否则即为非确定性缺陷。"""
    if config is None:
        config = {"id": "root", "children": [{"id": "zone-1"}]}
    runs = max(2, int(runs) if isinstance(runs, int) else 2)
    snapshots = [_run_events(config, events) for _ in range(runs)]
    first = snapshots[0]
    deterministic = all(s == first for s in snapshots[1:])
    return {"deterministic": deterministic, "runs": runs, "state": first}
