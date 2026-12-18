from __future__ import annotations

import json
import re
import tempfile
import time
from pathlib import Path
import urllib.parse
from typing import Any


VALUE_ROW_CHUNK = 500


class CloudReadError(RuntimeError):
    pass


class DocumentAccessDenied(CloudReadError):
    """飞书明确拒绝当前身份访问目标资源。"""


class SheetNotVisible(ValueError):
    """当前身份的目录中没有所选页签。"""


def _get_json(lark_client: Any, uri: str) -> dict[str, Any]:
    import lark_oapi as lark

    endpoint, _, query = uri.partition("?")
    request = (
        lark.BaseRequest.builder()
        .http_method(lark.HttpMethod.GET)
        .uri(endpoint)
        .queries(urllib.parse.parse_qsl(query, keep_blank_values=True))
        .token_types({lark.AccessTokenType.TENANT})
        .build()
    )
    from requests import RequestException

    try:
        response = lark_client.request(request)
    except (RequestException, TimeoutError) as exc:
        raise CloudReadError(f"飞书网络请求失败：{type(exc).__name__}") from exc
    raw = getattr(response, "raw", None)
    if raw is None:
        raise CloudReadError("飞书未返回响应")
    return _api_result(raw, uri)


def _api_result(response, uri):
    try:
        data = json.loads(response.content)
    except (TypeError, ValueError) as exc:
        raise CloudReadError(f"飞书响应格式异常（HTTP {response.status_code}）") from exc
    if not isinstance(data, dict):
        raise CloudReadError("飞书响应格式异常")
    code = data.get("code")
    if code != 0 or not 200 <= response.status_code < 300:
        message = f"飞书接口失败 HTTP {response.status_code} code={code}"
        if response.status_code in {200, 400, 403}:
            if uri.startswith("/open-apis/sheets/") and code in {90213, 91403}:
                raise DocumentAccessDenied(message)
            if uri.startswith("/open-apis/wiki/") and code == 131006:
                msg = str(data.get("msg") or "").lower()
                if "tenant" in msg:
                    raise CloudReadError(message + "（租户身份缺少读取权限）")
                if not any(word in msg for word in ("space", "parent", "scope")) and (
                    "node permission denied" in msg or "user needs read permission" in msg
                ):
                    raise DocumentAccessDenied(message)
        raise CloudReadError(message)
    payload = data.get("data")
    if not isinstance(payload, dict):
        raise CloudReadError("飞书未返回预期数据")
    return payload


def fetch_wiki_node(lark_client: Any, token: str) -> tuple[str, str]:
    quoted = urllib.parse.quote(token, safe="")
    try:
        data = _get_json(lark_client, f"/open-apis/wiki/v2/spaces/get_node?token={quoted}")
    except RuntimeError as exc:
        raise RuntimeError(f"解析 Wiki 节点失败：{exc}") from exc
    return _wiki_object(data)


def _wiki_object(data):
    node = data.get("node") if isinstance(data.get("node"), dict) else {}
    obj_type = str(node.get("obj_type") or "").lower()
    obj_token = str(node.get("obj_token") or "")
    if obj_type not in {"docx", "doc", "sheet", "bitable", "file"} or not obj_token:
        raise RuntimeError(f"Wiki 节点类型暂不支持: {obj_type or 'unknown'}")
    return obj_type, obj_token


def column_letters(count: int) -> str:
    if count < 1:
        return "A"
    letters = ""
    index = count
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def sheet_size(sheet: dict[str, Any]) -> tuple[int, int]:
    grid = sheet.get("gridProperties") or sheet.get("grid_properties") or {}
    if not isinstance(grid, dict):
        grid = {}
    rows = int(sheet.get("rowCount") or sheet.get("row_count") or grid.get("rowCount") or grid.get("row_count") or 0)
    cols = int(
        sheet.get("columnCount")
        or sheet.get("column_count")
        or grid.get("columnCount")
        or grid.get("column_count")
        or 0
    )
    return max(rows, 0), max(cols, 0)


def _cell_text(cell: Any) -> str:
    if cell is None:
        return ""
    if isinstance(cell, str):
        return cell.replace("\n", " ")
    if isinstance(cell, (int, float, bool)):
        return str(cell)
    if isinstance(cell, dict):
        for key in ("text", "link", "value"):
            if cell.get(key):
                return _cell_text(cell.get(key))
        return json.dumps(cell, ensure_ascii=False)[:180]
    if isinstance(cell, list):
        return " ".join(_cell_text(item) for item in cell)
    return str(cell).replace("\n", " ")


def _sheet_rows(lark_client: Any, sheet_path: str, sheet_id: str, rows: int, cols: int) -> list[Any]:
    end_col = column_letters(cols)
    collected: list[Any] = []
    start = 1
    while start <= rows:
        end = min(rows, start + VALUE_ROW_CHUNK - 1)
        range_name = urllib.parse.quote(f"{sheet_id}!A{start}:{end_col}{end}", safe="")
        values = _get_json(lark_client, f"{sheet_path}/values/{range_name}")
        collected.extend(((values.get("valueRange") or {}).get("values")) or [])
        start = end + 1
    return collected


def fetch_sheet_text(lark_client: Any, spreadsheet_token: str) -> str:
    sheet_path = f"/open-apis/sheets/v2/spreadsheets/{urllib.parse.quote(spreadsheet_token)}"
    meta = _get_json(lark_client, f"{sheet_path}/metainfo")
    sheets = meta.get("sheets") or []
    blocks: list[str] = []
    title = str((meta.get("properties") or {}).get("title") or spreadsheet_token)
    blocks.append(f"# 表格 {title}")
    if not sheets:
        blocks.append("（没有读到工作表。）")
        return "\n".join(blocks)
    for sheet in sheets:
        if not isinstance(sheet, dict):
            continue
        sheet_id = str(sheet.get("sheetId") or sheet.get("sheet_id") or "")
        sheet_title = str(sheet.get("title") or sheet_id or "sheet")
        blocks.append(f"\n## {sheet_title}")
        rows, cols = sheet_size(sheet)
        if not sheet_id or rows < 1 or cols < 1:
            blocks.append("（这个工作表是空的）")
            continue
        values = _sheet_rows(lark_client, sheet_path, sheet_id, rows, cols)
        if not values:
            blocks.append("（这个工作表是空的）")
            continue
        wrote = False
        for row in values:
            if not isinstance(row, list):
                continue
            cells = [_cell_text(cell) for cell in row]
            if any(cells):
                blocks.append(" | ".join(cells))
                wrote = True
        if not wrote:
            blocks.append("（这个工作表是空的）")
    return "\n".join(blocks).strip()


# Larger tool responses stay on disk.
INLINE_CHARS = 4000
MAX_EXPORT_BYTES = 80 * 1024 * 1024
CELL_RANGE = re.compile(r"([A-Z]{1,3})([1-9]\d{0,6})(?::([A-Z]{1,3})([1-9]\d{0,6}))?")


def _column_number(letters: str) -> int:
    number = 0
    for letter in letters:
        number = number * 26 + ord(letter) - ord("A") + 1
    return number


def _selected_range(area, rows, cols):
    match = CELL_RANGE.fullmatch(str(area).upper())
    if not match:
        raise ValueError("范围请使用 A1 或 A1:D20。")
    left, top, right, bottom = match.groups()
    x1, x2 = _column_number(left), _column_number(right or left)
    y1, y2 = int(top), int(bottom or top)
    if not (x1 <= x2 <= cols and y1 <= y2 <= rows):
        raise ValueError(f"范围超出工作表边界（{rows} 行，{cols} 列）或顺序错误。")
    return x1, y1, x2, y2


def _sheet_pages(get, token, item, args):
    path = "/open-apis/sheets/v2/spreadsheets/" + urllib.parse.quote(token, safe="")
    meta = get(path + "/metainfo")
    sheets = []
    for tab in meta.get("sheets") or []:
        rows, cols = sheet_size(tab)
        sheets.append(dict(id=tab.get("sheetId") or tab.get("sheet_id"), title=tab.get("title"),
                           rows=rows, columns=cols))
    selector = args.get("sheet") or item.sheet_id
    area = args.get("range") or item.cell_range
    operation = args["operation"]
    if operation == "export" and not selector and not args.get("all_sheets") and len(sheets) != 1:
        raise ValueError("请指定页签，或明确设置 all_sheets 导出整本。")
    if operation == "info" or (not selector and not args.get("all_sheets") and len(sheets) != 1):
        yield {"title": (meta.get("properties") or {}).get("title"), "sheets": sheets,
               "linked_sheet": item.sheet_id, "linked_range": item.cell_range,
               "status": "请选择页签后读取内容" if operation != "info" else "目录"}
        return
    if args.get("all_sheets"):
        if operation != "export" or selector or area:
            raise ValueError("all_sheets 仅适用于整本导出。")
        chosen = sheets
        area = ""
    else:
        if selector:
            chosen = [tab for tab in sheets if selector == tab["id"]]
            if not chosen:
                chosen = [tab for tab in sheets if selector == tab["title"]]
        else:
            chosen = sheets
        if not chosen:
            raise SheetNotVisible("读取页签目录成功，未找到指定页签。")
        if len(chosen) != 1:
            raise ValueError("指定页签名称不唯一，请使用页签 ID。")
    for tab in chosen:
        rows, cols = tab["rows"], tab["columns"]
        if operation == "export" and not area and (not rows or not cols):
            yield {"sheet": tab, "values": []}
            continue
        if area:
            x1, y1, x2, y2 = _selected_range(area, rows, cols)
        elif operation == "read":
            if not rows or not cols:
                raise ValueError("目录中工作表的尺寸为零，无法选择实际单元格验证。")
            x1, y1, x2, y2 = 1, 1, min(12, cols), min(12, rows)
        else:
            x1, y1, x2, y2 = 1, 1, cols, rows
        if operation == "read" and (x2 - x1 + 1) * (y2 - y1 + 1) > 5000:
            raise ValueError("单次 read 最多 5000 个单元格，请缩小范围或用 export。")
        step = min(500, max(1, 5000 // (x2 - x1 + 1)))
        for row in range(y1, y2 + 1, step):
            end = min(y2, row + step - 1)
            address = f"{column_letters(x1)}{row}:{column_letters(x2)}{end}"
            name = urllib.parse.quote(f"{tab['id']}!{address}", safe="")
            response = get(path + "/values/" + name)
            values = response.get("valueRange")
            if not isinstance(values, dict):
                raise RuntimeError(f"飞书没有返回 {address} 的单元格范围。")
            actual = values.get("range") or ""
            actual_sheet, _, actual_area = actual.partition("!")
            if actual and (actual_sheet != tab["id"] or actual_area.upper() != address):
                raise RuntimeError(f"返回的单元格范围 {actual} 与请求 {address} 不一致。")
            matrix = values.get("values") or []
            if not isinstance(matrix, list) or any(not isinstance(line, list) for line in matrix):
                raise RuntimeError("飞书返回的单元格内容不是二维数据。")
            yield {"sheet": tab["id"], "title": tab["title"], "range": address, "values": matrix}


def _list_pages(get, path, query, operation):
    params = {key: value for key, value in query.items() if value}
    seen = set()
    while True:
        data = get(path + "?" + urllib.parse.urlencode(params))
        more = bool(data.get("has_more"))
        token = data.get("page_token") or ""
        if more and (not token or token in seen or token == params.get("page_token")):
            raise RuntimeError("飞书返回了无效的续页位置。")
        yield {"items": data.get("items") or [], "has_more": more, "next_page": token if more else ""}
        if not more or operation != "export":
            return
        seen.add(token)
        params["page_token"] = token


def _document_pages(get, kind, token, item, args):
    operation = args["operation"]
    key = urllib.parse.quote(token, safe="")
    if kind == "sheet":
        yield from _sheet_pages(get, token, item, args)
    elif kind == "bitable":
        base = "/open-apis/bitable/v1/apps/" + key + "/tables"
        table = args.get("table") or item.table_id
        tables = _list_pages(get, base, {"page_size": 100, "page_token": args.get("page_token")}, operation)
        view = args.get("view") or item.view_id
        if not table:
            if view:
                raise ValueError("按视图读取需要指定数据表。")
            if operation != "export":
                yield from tables
                return
            table_ids = [record["table_id"] for page in tables for record in page["items"]]
        else:
            table_ids = [table]
        for tid in table_ids:
            table_path = base + "/" + urllib.parse.quote(tid, safe="")
            if operation == "info":
                yield from _list_pages(get, table_path + "/fields",
                                       {"page_size": 100, "view_id": view, "page_token": args.get("page_token")}, operation)
                return
            query = {"page_size": 100, "view_id": view, "page_token": args.get("page_token") if table else ""}
            if args.get("fields"):
                query["field_names"] = json.dumps(args["fields"], ensure_ascii=False)
            try:
                for page in _list_pages(get, table_path + "/records", query, operation):
                    yield {"table": tid, "view": view, **page}
                    query["page_token"] = page["next_page"]
            except CloudReadError as exc:
                if operation != "export":
                    raise
                yield {"partial": True, "table": tid, "view": view, "error": str(exc),
                       "resume_from": query.get("page_token") or ""}

    elif kind == "docx":
        base = "/open-apis/docx/v1/documents/" + key
        if operation == "info":
            yield get(base)
            return
        path = base + "/blocks"
        block_id = args.get("block_id") or urllib.parse.urlsplit(item.url).fragment
        query = {"page_size": 100, "page_token": args.get("page_token")}
        if block_id and not re.fullmatch(r"[A-Za-z0-9_-]+", block_id):
            raise ValueError("链接锚点无法定位到文档块，请指定 block_id 或使用无锚点链接。")
        if block_id:
            target = path + "/" + urllib.parse.quote(block_id, safe="")
            if not args.get("page_token"):
                block = get(target).get("block")
                if not block:
                    raise CloudReadError("未找到指定文档块。")
                yield {"items": [block], "block_id": block_id}
                if not block.get("children"):
                    return
            path = target + "/children"
            query["with_descendants"] = "true"
        # Native table blocks contain ordered cell IDs and row/column counts.
        # Preserve child IDs, rich text and embedded Sheet tokens as returned.
        for page in _list_pages(get, path, query, operation):
            for block in page["items"]:
                table = block.get("table") or {}
                width = (table.get("property") or {}).get("column_size") or 0
                if width and table.get("cells"):
                    cells = table["cells"]
                    table["rows_of_cell_ids"] = [cells[i:i + width] for i in range(0, len(cells), width)]
            yield page
    elif kind == "doc":
        if operation == "info":
            yield {"type": "旧版文档", "url": item.url}
        else:
            yield get("/open-apis/doc/v2/" + key + "/raw_content")
    else:
        raise ValueError("暂不支持读取此类型的飞书文档。")


def _save_document_pages(pages, folder, operation, check):
    count = size = missing = 0
    first = ""
    path = None
    stream = None
    try:
        for page in pages:
            check()
            line = json.dumps(page, ensure_ascii=False, separators=(",", ":"))
            count += 1
            missing += int(bool(page.get("partial")))
            size += len(line.encode("utf-8")) + 1
            if size > MAX_EXPORT_BYTES:
                raise ValueError("结果超过单次导出大小，请指定页签、字段或更小的范围。")
            if count == 1 and operation != "export" and len(line) <= INLINE_CHARS:
                first = line
                continue
            if stream is None:
                stream = tempfile.NamedTemporaryFile(dir=folder, prefix="document_", suffix=".jsonl",
                                                     mode="w", encoding="utf-8", delete=False)
                path = Path(stream.name)
                if first:
                    stream.write(first + "\n")
            stream.write(line + "\n")
        if stream:
            stream.close()
        check()
        if path:
            result = f"已保存本次请求的 {count} 段数据，共 {size} 字节。文件：{path}"
            if missing:
                result += f"\n部分完成：{missing} 个数据表读取失败，文件包含失败位置和续读参数。"
            if count and page.get("has_more"):
                result += f"\n还有下一页，page_token={page['next_page']}"
            return result
        return first or "结果为空。"
    except BaseException:
        if stream:
            stream.close()
        if path:
            path.unlink(missing_ok=True)
        raise


def _download_drive(client, token, folder, check, deadline):
    import requests
    from lark_oapi.api.drive.v1 import DownloadFileRequest
    from lark_oapi.core.model import RequestOption
    from lark_oapi.core.token import verify
    from lark_oapi.core.utils import Files
    from bridge.feishu.media.parse import _safe_name

    request = DownloadFileRequest.builder().file_token(token).build()
    option = RequestOption()
    verify(client.drive.v1.file.config, request, option)
    check()
    endpoint = "https://open.feishu.cn/open-apis/drive/v1/files/" + urllib.parse.quote(token, safe="") + "/download"
    headers = {"Authorization": "Bearer " + option.tenant_access_token}
    path = None
    try:
        with requests.get(endpoint, headers=headers, stream=True, allow_redirects=False, timeout=(10, 30)) as response:
            if response.status_code != 200:
                raise CloudReadError(f"云盘原件下载失败 HTTP {response.status_code}")
            name = _safe_name(Files.parse_file_name(response.headers) or "file.bin", "file.bin")
            with tempfile.NamedTemporaryFile(dir=folder, prefix="drive_", suffix="_" + name, delete=False) as output:
                path = Path(output.name)
                size = 0
                for chunk in response.iter_content(65536):
                    check()
                    size += len(chunk)
                    if size > MAX_EXPORT_BYTES or time.monotonic() > deadline:
                        raise ValueError("云盘下载超过单次大小或时间上限。")
                    output.write(chunk)
        check()
        return f"已下载云盘原件：{path}"
    except BaseException:
        if path:
            path.unlink(missing_ok=True)
        raise


def read_feishu_document(client, args, folder, check):
    """只使用当前应用的租户身份访问已向机器人开放的文档。"""
    from bridge.feishu.media.parse import CLOUD_KINDS, extract_doc_links
    url = str(args.get("url") or "").strip()
    matches = extract_doc_links(url)
    if len(matches) != 1 or matches[0].url != url or matches[0].kind not in CLOUD_KINDS:
        raise ValueError("请提供完整的飞书文档、表格、知识库或云盘链接。")
    item = matches[0]
    if urllib.parse.urlsplit(url).hostname.endswith("larksuite.com"):
        raise ValueError("当前部署连接飞书中国区，不能跨区读取 Lark 链接。")
    operation = args.get("operation", "info")
    if operation not in {"info", "read", "export"}:
        raise ValueError("operation 应为 info、read 或 export。")
    args = {**args, "operation": operation}
    check_turn = check
    deadline = time.monotonic() + 180

    def check():
        check_turn()
        if time.monotonic() >= deadline:
            raise TimeoutError("本次文档读取超时，请缩小范围后重试。")

    check()
    kind, token = item.kind, item.token
    calls = 0

    def get(uri):
        nonlocal calls
        check()
        calls += 1
        if calls > 1000:
            raise ValueError("单次请求页数过多，请缩小范围后读取。")
        try:
            result = _get_json(client, uri)
        except DocumentAccessDenied as exc:
            raise DocumentAccessDenied(f"请确认机器人有权读取目标文档（{exc}）。") from exc
        check()
        return result

    if kind == "wiki":
        key = urllib.parse.quote(token, safe="")
        kind, token = _wiki_object(get("/open-apis/wiki/v2/spaces/get_node?token=" + key))
        if kind != "sheet" and (item.sheet_id or item.cell_range or args.get("sheet")
                               or args.get("range") or args.get("all_sheets")):
            raise ValueError("请求指定了电子表格页签或范围，但链接指向的资源不是电子表格。")
    elif kind == "doc" and item.category == "docx":
        kind = "docx"
    if kind in {"drive", "file"}:
        if operation == "info":
            return "飞书云盘原件。用 read 或 export 下载后按实际格式打开。"
        return _download_drive(client, token, folder, check, deadline)
    pages = _document_pages(get, kind, token, item, args)
    if operation == "info":
        pages = ({"resource_type": kind, **page} for page in pages)
    if kind == "sheet":
        pages = ({"read_identity": "应用", **page} for page in pages)
    return _save_document_pages(pages, folder, operation, check)
