# -*- coding: utf-8 -*-
"""流程卡二维码提取与解码。

.xls：OLE Workbook 流 → BIFF 记录 → 按 FFD8/FFD9 出现顺序切 JPEG（切片从 FFD8 开始）
→ zxing-cpp 解码。算法来自扫码报工demo/extract_demo_data.py（3 张真实卡 60/60 已实测），
实现时必须保留：图片按 BIFF 记录分块存储，每张图的 EOI 与下一张图的 SOI 可能落在同一
条记录里，且中间可被任意记录类型打断——正确做法是逐记录扫描标记出现顺序，维护
「正在收集的图片」状态。

.pdf（兜底）：pymupdf 提取内嵌图片（保持页面顺序）+ 文本。
"""
import io
import json
import struct

import olefile
from PIL import Image
import zxingcpp


def parse_biff_records(stream):
    """BIFF 流 -> [(记录类型, 载荷)]；尾部截断的记录丢弃。"""
    recs = []
    i, n = 0, len(stream)
    while i + 4 <= n:
        rt, ln = struct.unpack("<HH", stream[i:i + 4])
        if i + 4 + ln > n:
            break
        recs.append((rt, stream[i + 4:i + 4 + ln]))
        i += 4 + ln
    return recs


def workbook_payloads(path):
    """读 .xls 的 OLE Workbook 流并解析为 BIFF 记录。"""
    with olefile.OleFileIO(path) as ole:
        name = 'Workbook' if ole.exists('Workbook') else 'Book'
        return parse_biff_records(ole.openstream(name).read())


def extract_jpegs(recs):
    """按 SOI/EOI 标记出现顺序切出所有 JPEG（切片必须从 FFD8 本身开始）。"""
    imgs = []
    cur = None  # bytearray，正在收集的图片
    for _rt, p in recs:
        pos = 0
        while True:
            i8 = p.find(b"\xff\xd8", pos)
            i9 = p.find(b"\xff\xd9", pos)
            if i8 < 0 and i9 < 0:
                break
            if i9 < 0 or (0 <= i8 < i9):      # SOI
                if cur is None:
                    cur = bytearray(p[i8:i8 + 2])
                else:
                    cur += p[pos:i8 + 2]
                pos = i8 + 2
            else:                              # EOI
                if cur is not None:
                    cur += p[pos:i9 + 2]
                    imgs.append(bytes(cur))
                    cur = None
                pos = i9 + 2
        if cur is not None:
            cur += p[pos:]
    return imgs


def decode_qr(jpg):
    """zxing-cpp 解码一张 JPEG，失败返回 None。"""
    try:
        img = Image.open(io.BytesIO(jpg))
        img.load()
        rs = zxingcpp.read_barcodes(img)
    except Exception:
        return None
    return rs[0].text if len(rs) == 1 else None


def _pymupdf():
    try:
        import pymupdf
    except ImportError:
        import fitz as pymupdf
    return pymupdf


def extract_pdf_images(path):
    """PDF 兜底：按页面顺序提取内嵌图片字节。"""
    fitz = _pymupdf()
    doc = fitz.open(path)
    try:
        out = []
        for page in doc:
            for xref, *_ in page.get_images(full=True):
                try:
                    out.append(doc.extract_image(xref)["image"])
                except Exception:
                    continue
        return out
    finally:
        doc.close()


def extract_images(path):
    """按扩展名分派：.xls 走 BIFF 切片，.pdf 走 pymupdf。"""
    lower = path.lower()
    if lower.endswith(".pdf"):
        return extract_pdf_images(path)
    return extract_jpegs(workbook_payloads(path))


def extract_pdf_text(path):
    """PDF 兜底：提取全部文本（用于卡面订单头/工序行解析）。"""
    fitz = _pymupdf()
    doc = fitz.open(path)
    try:
        return "\n".join(page.get_text() for page in doc)
    finally:
        doc.close()


def parse_qr_json(text):
    """二维码文本 -> JSON dict；非 JSON / 缺字段 -> None。"""
    try:
        def unique_object(pairs):
            obj={}
            for key,value in pairs:
                if key in obj: raise ValueError('重复JSON字段')
                obj[key]=value
            return obj
        def reject_constant(value): raise ValueError('非有限JSON数值')
        d = json.loads(text,object_pairs_hook=unique_object,parse_constant=reject_constant)
    except Exception:
        return None
    return d if isinstance(d, dict) else None


def code_kind(data):
    """码 JSON 分类：'op'（工序码）/ 'material'（物料码）/ None（无效）。"""
    if not isinstance(data, dict):
        return None
    if data.get("productionOrderCode") and data.get("workingProcedureCode"):
        return "op"
    if data.get("materialCode"):
        return "material"
    return None


def extract_card_qrs(path):
    """提取每个图片实例的二维码和来源位置；不以图片顺序推断归属。"""
    if not str(path).lower().endswith('.pdf'):
        return extract_xls_drawing_qrs(path)
    out = []
    with _pymupdf().open(path) as doc:
        for page_index, page in enumerate(doc):
            for block in page.get_text('dict')['blocks']:
                if block.get('type') != 1:
                    continue
                jpg = block['image']
                text = decode_qr(jpg)
                data = parse_qr_json(text) if text else None
                out.append({
                    "jpg": jpg, "text": text, "data": data, "kind": code_kind(data),
                    "source_location": {"image_index": len(out), "sheet_index": 0,
                                        "page": page_index + 1, "bbox": list(block['bbox']),
                                        "evidence": "pdf_image_bbox"},
                })
    return out


def _officeart(data):
    """Strict OfficeArt records. Containers are assembled across BIFF/OBJ boundaries."""
    data = memoryview(data)
    pos = 0
    while pos < len(data):
        if pos + 8 > len(data):
            raise ValueError('OfficeArt记录头截断，绘图覆盖无法确认')
        flags, kind, size = struct.unpack_from('<HHI', data, pos)
        end = pos + 8 + size
        if end > len(data):
            raise ValueError('OfficeArt记录截断，绘图覆盖无法确认')
        body = data[pos+8:end]
        yield flags, kind, body
        pos = end


def _walk_officeart(data):
    for flags, kind, body in _officeart(data):
        yield flags, kind, body
        if flags & 15 == 15:
            yield from _walk_officeart(body)


def _blip_image(body):
    # OfficeArtBSE: 36-byte fixed header, optional name, embedded BLIP.
    if len(body) < 36:
        return None
    start = 36 + body[33]
    if start + 8 > len(body):
        return None  # delayed/unsupported BLIP: never shift later indices
    flags, kind, size = struct.unpack_from('<HHI', body, start)
    image_body = body[start+8:start+8+size]
    if len(image_body) != size:
        return None
    # JPEG/PNG/DIB have one or two UIDs followed by a one-byte tag.
    signatures = {0xf01d: (0x46a, 0x46b), 0xf01e: (0x6e0, 0x6e1),
                  0xf01f: (0x7a8, 0x7a9)}
    if kind not in signatures or flags >> 4 not in signatures[kind]:
        return None
    skip = 17 if flags >> 4 == signatures[kind][0] else 33
    return bytes(image_body[skip:])


def extract_xls_drawing_qrs(path):
    """Resolve BStore (one-based pib) to every anchored shape, including reused images.

    BIFF drawing chunks within a sheet belong to one OfficeArt container even when
    OBJ records intervene. No global image ordering is used for card association.
    Unknown image encodings remain anchored undecodable evidence.
    """
    recs = workbook_payloads(path)
    global_drawing = bytearray()
    sheets = {}
    sheet_index = -1
    active = None
    for kind, body in recs:
        if kind == 0x809 and len(body) >= 4:
            if struct.unpack_from('<H', body, 2)[0] == 0x10:
                sheet_index += 1
        if kind in (0xeb, 0xec):
            active = kind
        elif kind != 0x3c:
            active = None
        if kind == 0xeb or (kind == 0x3c and active == 0xeb):
            global_drawing.extend(body)
        elif kind == 0xec or (kind == 0x3c and active == 0xec):
            sheets.setdefault(sheet_index, bytearray()).extend(body)
    images = [None]
    for _flags, kind, body in _walk_officeart(global_drawing):
        if kind == 0xf007:
            images.append(_blip_image(body))
    decoded = {}
    out = []
    for sheet, drawing in sheets.items():
        for _flags, kind, shape in _walk_officeart(drawing):
            if kind != 0xf004:
                continue
            pib, anchor, shape_id = None, None, None
            for flags, child_kind, body in _officeart(shape):
                if child_kind == 0xf00a and len(body) >= 8:
                    shape_id = struct.unpack_from('<I', body)[0]
                elif child_kind == 0xf00b:
                    count = flags >> 4
                    if len(body) < count * 6:
                        raise ValueError('绘图属性截断')
                    for i in range(count):
                        key, value = struct.unpack_from('<HI', body, i*6)
                        if key == 0x4104:  # pib, fBid=1, fComplex=0
                            pib = value
                elif child_kind == 0xf010 and len(body) == 18:
                    a = struct.unpack('<9H', body)
                    anchor = dict(row=a[3], column=a[1], row_end=a[7], column_end=a[5],
                                  dx=a[2], dy=a[4])
            if pib is None:
                continue
            image = images[pib] if 0 < pib < len(images) else None
            if pib not in decoded:
                text = decode_qr(image) if image else None
                data = parse_qr_json(text) if text else None
                decoded[pib] = (text, data, code_kind(data))
            text, data, qr_kind = decoded[pib]
            location = dict(anchor or {}, sheet_index=sheet, shape_id=shape_id, blip_id=pib,
                            evidence='xls_client_anchor' if anchor else 'xls_unlocated')
            out.append(dict(jpg=image, text=text, data=data, kind=qr_kind, source_location=location))
    return out
