"""Check parsed document rows against the item database and the number rules.

Warn-only: nothing here edits the document. Each finding says where the
problem is (sheet, pack, row, cell), what the document has, what it should be,
and why.

Severity:
  error -> wrong for sure (database or a rule Dalif confirmed)
  warn  -> suspicious, a person should look
  info  -> worth knowing, not a mistake
"""
import re
from collections import Counter

from .normalize import (QTY_SUFFIX, display_core, UPGRADE_BITS, chaos_upgrade_in_name, kind_with_upgrade, describe_kind, is_no_id, variant_key, has_value, without_value, flag_residual, full_name_key, kind_fields, strip_upgrade, upgrade_in_name, is_e_notation, option_matches_qty, name_key, period_key, qty_in_name, text,
                        to_int, yes_no, yn)
from .sheet import FIELD_LABELS

# Rule catalogue: code -> (default severity when confirmed, title)
RULES = {
    "NUMBER_E":        "เลขถูกปัดเป็น E-notation",
    "NUMBER_DISPLAY_E": "เลขแสดงเป็น E-notation",
    "NUMBER":          "ช่องตัวเลขอ่านไม่ได้",
    "YES_NO":          "ต้องเป็น Yes หรือ No",
    "MISSING":         "ช่องสำคัญว่าง",
    "UNKNOWN_ITEM":    "ตรวจเจอไอเทมใหม่ (ยังไม่มีในคลัง)",
    "INDEX_NAME":      "ItemIndex กับชื่อไอเทมไม่ตรงกัน",
    "NAME":            "ชื่อไม่ตรงกับฐานข้อมูล",
    "KIND":            "ItemKind ไม่ตรงกับฐานข้อมูล",
    "KIND_STRUCT":     "ItemKind ไม่ได้สร้างจาก ItemIndex",
    "KIND_FLAG":       "ItemKind มี flag ที่ไม่เคยพบ",
    "KIND_VARIANT":    "ItemKind แบบนี้ยังไม่เคยเห็นสำหรับไอเทมนี้",
    "NO_ID":           "ไม่มีเลขไอเทม",
    "NEW_ID":          "ไอเทมใหม่ยังไม่มีเลข",
    "NO_PERIOD":       "Period ว่าง",
    "BIND_BIT":        "ItemKind กับ Trade ขัดกัน",
    "TRADE_KIND":      "ItemKind = ItemIndex แต่ Trade ไม่ใช่ Yes",
    "UPGRADE":         "ระดับตีบวกใน ItemKind ไม่ตรงกับชื่อ",
    "CHAOS_UPGRADE":   "ItemKind ไม่ตรงกับ Chaos Upgrade ในชื่อ",
    "STACKABLE":       "Stackable ไม่ตรงกับฐานข้อมูล",
    "ITEMMOVE":        "Trade ไม่ตรงกับฐานข้อมูล",
    "QTY_OPTION":      "จำนวนในชื่อไม่ตรงกับ ItemOption",
    "PERIOD":          "Period ไม่ตรงกับ DurationIndex",
    "OPTION_PERIOD":   "Blessing Bead: ItemOption (ระยะเวลาถือครอง) ไม่ตรงกับ Period",
    "BEAD_TIME":       "Blessing Bead: เวลาในชื่อไม่ตรงกับ DurationIndex",
    "DURATION_UNKNOWN": "DurationIndex ไม่มีในตาราง",
    "DISPLAY_NAME":    "Item Name กับ Display Name ไม่ตรงกัน",
    "NAME_VALUE":      "ชื่อไอเทมไม่ได้บอกค่าในวงเล็บ",
    "AMOUNT":          "Amount ไม่ถูกต้อง",
    "DUPLICATE":       "ไอเทมซ้ำในแพ็คเดียวกัน",
    "NEW_VARIANT":     "รูปแบบใหม่ที่ยังไม่เคยใช้",
    "LIBRARY_DIFF":    "ไม่ตรงกับประวัติในคลังไอเทม",
    "MISSING_COLUMN":  "ตารางไม่มีคอลัมน์ที่ต้องตรวจ",
}

# Rules that are errors only after Dalif confirms them (rules.json "confirmed").
NEEDS_CONFIRM = {"KIND_STRUCT", "BIND_BIT", "QTY_OPTION", "DISPLAY_NAME", "PERIOD"}
ALWAYS_ERROR = {"OPTION_PERIOD", "BEAD_TIME", "TRADE_KIND", "CHAOS_UPGRADE", "LIBRARY_DIFF", "NUMBER_E", "NUMBER", "YES_NO", "INDEX_NAME", "KIND", "STACKABLE",
                "ITEMMOVE", "AMOUNT", "MISSING"}
# "(1 Day)", "(30 Days)", "(15 min)", "(2 hr)", "(7 วัน)" written inside an item name
TIME_IN_NAME = re.compile(
    r"(?:\(\s*|\s)(\d+\s*(?:days?|d|วัน|hours?|hrs?|h|ชั่วโมง|ชม|minutes?|mins?|นาที))\.?\s*(?:\)|$)", re.I)
ALWAYS_INFO = {"NEW_VARIANT"}

NUMERIC = ("kind", "index", "option", "duration")
REQUIRED_COLUMNS = ("kind", "index", "option", "duration", "itemmove", "name", "period")


class Checker:
    def __init__(self, db):
        self.db = db
        self.confirmed = set((db.rules or {}).get("confirmed", []))
        # items that legitimately have no item numbers in this game (rules.json "no_id_items")
        self.no_id_keys = [name_key(n) for n in ((db.rules or {}).get("no_id_items") or {})]
        # items whose ItemOption is the ownership period (DurationIndex code) and whose DurationIndex is
        # the effect time in the name, e.g. Blessing Bead (rules.json "option_is_period", Dalif 2026-11-17)
        self.option_period_keys = [name_key(n) for n in ((db.rules or {}).get("option_is_period") or {})]
        self.masks = db.known_masks()
        self.residuals = {flag_residual(m) for m in self.masks if m >= 0} | {0}

    def severity(self, code):
        if code in ALWAYS_INFO:
            return "info"
        if code in ALWAYS_ERROR:
            return "error"
        if code in NEEDS_CONFIRM:
            return "error" if code in self.confirmed else "warn"
        return "warn"

    # ------------------------------------------------------------------
    def check_rows(self, rows):
        findings = []
        seen = Counter()
        tables_reported = set()
        for r in rows:
            missing = [f for f in REQUIRED_COLUMNS if f not in r["columns"]]
            tkey = (r["sheet"], r["pack"])
            if missing and tkey not in tables_reported:
                tables_reported.add(tkey)
                findings.append(self._f(r, "MISSING_COLUMN", None, "",
                                        "เพิ่มคอลัมน์ " + ", ".join(FIELD_LABELS[f] for f in missing),
                                        "ตารางนี้ไม่มีคอลัมน์ " + ", ".join(FIELD_LABELS[f] for f in missing)
                                        + " จึงตรวจช่องนั้นไม่ได้"))
            row_findings = self.check_row(r)
            if any(x["code"] == "UNKNOWN_ITEM" for x in row_findings):
                new_item = new_item_from_row(r)
                for x in row_findings:
                    if x["code"] == "UNKNOWN_ITEM":
                        x["new_item"] = new_item      # lets an admin add it to the library in one click
            findings.extend(row_findings)
            ident = (r["sheet"], r.get("table", r["pack"]), to_int(r["values"].get("kind")), to_int(r["values"].get("index")),
                     to_int(r["values"].get("option")), to_int(r["values"].get("duration")))
            if ident[3] is not None:
                seen[ident] += 1
                if seen[ident] == 2:
                    findings.append(self._f(r, "DUPLICATE", "index", r["values"].get("index"), "",
                                            "ไอเทมเดียวกัน (ItemIndex, ItemOption, DurationIndex ซ้ำ) อยู่ในแพ็คนี้มากกว่า 1 แถว"))
        return findings

    def _f(self, r, code, field, value, expected, message):
        return {
            "severity": self.severity(code),
            "code": code,
            "rule": RULES[code],
            "sheet": r["sheet"],
            "pack": r["pack"],
            "row": r["row"],
            "cell": r["cells"].get(field, "แถว %d" % r["row"]) if field else "แถว %d" % r["row"],
            "field": FIELD_LABELS.get(field, "") if field else "",
            "item": text(r["values"].get("name")) or text(r["values"].get("display_name")),
            "value": text(value),
            "expected": text(expected),
            "message": message,
        }

    def check_row(self, r):
        v, d, db = r["values"], r["display"], self.db
        out = []
        f = lambda *a: out.append(self._f(r, *a))  # noqa: E731
        cols = set(r["columns"])

        # 0. items that have no numbers in this game at all (e.g. PC "Platinum Wing")
        nk0 = name_key(v.get("name") or v.get("display_name"))
        if nk0 and any(nk0.startswith(k) for k in self.no_id_keys) \
                and not any(text(v.get(fld)) for fld in ("kind", "index", "option")):
            return out

        # 1. numbers must be exact whole numbers
        n = {}
        new_ids = [fld for fld in NUMERIC if fld in cols and is_no_id(v.get(fld))]
        if new_ids:
            f("NEW_ID", new_ids[0], v.get(new_ids[0]), "",
              "ไอเทมนี้ยังไม่มีเลข (เขียนว่า \"%s\") ต้องใส่ ItemKind / ItemIndex จริงก่อนส่งต่อ" % text(v.get(new_ids[0])))
        for fld in NUMERIC:
            if fld not in cols or fld in new_ids:
                n[fld] = None
                continue
            raw = v.get(fld)
            if text(raw) == "":
                n[fld] = None
                if fld in ("kind", "index"):
                    if new_ids:
                        continue
                    if text(v.get("name")) or text(v.get("display_name")):
                        if fld == "kind" or text(v.get("kind")) == "":
                            f("NO_ID", fld, "", "ใส่ " + FIELD_LABELS[fld],
                              "แถวนี้ไม่มี %s ถ้าเป็นรางวัลที่ไม่ใช่ไอเทม (เช่น Title) ข้ามได้" % FIELD_LABELS[fld])
                    else:
                        f("MISSING", fld, "", "ใส่ " + FIELD_LABELS[fld], FIELD_LABELS[fld] + " ว่าง")
                continue
            if is_e_notation(raw):
                n[fld] = None
                f("NUMBER_E", fld, raw, self._expected_from_db(fld, v),
                  "ค่าถูกเก็บเป็นข้อความแบบ E (%s) เลขหลักท้ายหายไปแล้ว ต้องพิมพ์เลขเต็มใหม่" % text(raw))
                continue
            n[fld] = to_int(raw)
            if n[fld] is None:
                f("NUMBER", fld, raw, "เลขจำนวนเต็ม", FIELD_LABELS[fld] + " ต้องเป็นเลขจำนวนเต็ม")
            elif is_e_notation(d.get(fld)):
                f("NUMBER_DISPLAY_E", fld, d.get(fld), str(n[fld]),
                  "ค่าในเซลล์ถูกต้อง แต่แสดงเป็น E ถ้ามีคนก๊อปไปใช้จะได้เลขผิด ให้ตั้ง Format เป็น Number ไม่มีทศนิยม")

        stack = move = None
        for fld in ("itemmove",):
            if fld in cols and text(v.get(fld)) != "":
                b = yes_no(v.get(fld))
                if b is None:
                    f("YES_NO", fld, v.get(fld), "Yes / No", FIELD_LABELS[fld] + " ต้องเป็น Yes หรือ No")
                if fld == "stackable":
                    stack = b
                else:
                    move = b

        kind, idx, opt, dur = n["kind"], n["index"], n["option"], n["duration"]
        name = text(v.get("name"))
        dname = display_core(v.get("display_name"))   # "◆ No (1) :Name x20 EA" -> "Name x20"
        nk = name_key(name)

        # 2. identity: ItemIndex <-> name
        cands = db.by_index.get(idx, []) if idx is not None else []
        name_hits = db.by_name.get(nk, []) if nk else []
        if not name_hits and dname:
            name_hits = db.by_name.get(name_key(dname), [])
        other_idx = sorted({h["index"] for h in name_hits if h["index"] != idx})
        if idx is not None and not cands:
            if other_idx:
                f("INDEX_NAME", "index", idx, " / ".join(map(str, other_idx)),
                  "ItemIndex %s ไม่มีในฐานข้อมูล %s แต่ชื่อ \"%s\" ใช้ ItemIndex %s"
                  % (idx, db.game.upper(), name, " / ".join(map(str, other_idx))))
            else:
                f("UNKNOWN_ITEM", "index", idx, "",
                  "ไม่พบ ItemIndex %s และชื่อนี้ในฐานข้อมูล %s ถ้าเป็นไอเทมใหม่ ให้ admin ตรวจแล้วเพิ่มเข้าฐานข้อมูล"
                  % (idx, db.game.upper()))
        elif cands:
            # container items (e.g. costume GiftBox 33558006) share one ItemIndex and pick
            # the content with ItemOption -> compare names with the same option first
            bead = self.option_is_period(name, dname)
            same_opt = [c for c in cands if opt is not None and c["option"] == opt and not bead]
            named = same_opt or cands
            # the +N in a name lives in ItemKind, so "Belt +14" and "Belt +15" are one item
            kf_doc = kind_fields(kind, idx)
            key = (lambda x: name_key(strip_upgrade(x))) if (kf_doc and kf_doc["upgrade"]) else name_key
            db_names = set()
            for c in named:
                for x in [c["name"], c["display_name"]] + c.get("aliases", []):
                    db_names.add(key(x))
            db_names.discard("")
            name_ok = (key(name) in db_names) or bool(dname and key(dname) in db_names)
            dur_key = (db.durations.get(dur) or {}).get("key") if dur is not None else None
            doc_times = {period_key(t) for t in TIME_IN_NAME.findall(name + " " + dname)}
            if not name_ok and name and (bead or (dur_key and dur_key in doc_times)):
                # the time in the name is the DurationIndex time ("(1 hr)" with DurationIndex 1) -> a new
                # duration of a known item, not a wrong name (Dalif 2026-11-13: Blessing Bead - WEXP
                # UP(1000%)(1 hr) is right; the library only had 2 ชม. / 1 วัน). Only when the time agrees
                # with DurationIndex: Holy Water "(15 นาที)" vs "(30 นาที)" is an effect time, not this.
                tkey = lambda x: key(TIME_IN_NAME.sub(" ", text(x)))
                t_names = {tkey(x) for c in named for x in [c["name"], c["display_name"]] + c.get("aliases", [])}
                t_names.discard("")
                name_ok = (tkey(name) in t_names) or bool(dname and tkey(dname) in t_names)
            container = len({name_key(c["name"]) for c in cands}) > 1 and not same_opt and opt is not None \
                and not bead
            kinds = db.values(idx, "kind")
            identity_broken = False
            if name and not name_ok and container and not other_idx:
                # a box that picks its content by ItemOption, with an option we have never seen
                identity_broken = True
                f("UNKNOWN_ITEM", "option", opt, "",
                  "ItemIndex %s เป็นกล่องที่ใช้ ItemOption เลือกของข้างใน ยังไม่เคยเห็น ItemOption %s (\"%s\") "
                  "ในคลัง ถ้าเป็นของใหม่ ให้ admin เพิ่มเข้าคลัง" % (idx, opt, name))
            elif name and not name_ok:
                identity_broken = True
                real = sorted({c["name"] for c in named if c["name"]})
                # the "xN" in a library name is that row's quantity (= its ItemOption), not part of the name:
                # suggest the name with this document's own quantity (Dalif 2026-11-25: Epaulet ... x5 vs option 1)
                q_doc = qty_in_name(name)
                real = sorted({QTY_SUFFIX.sub("", x).strip() + (" x%d" % q_doc if q_doc else "") for x in real})
                hit_kinds = {h["kind"] for h in name_hits}
                if other_idx and kind is not None and kind in hit_kinds and kind not in kinds:
                    # ItemKind and name agree on another item -> the ItemIndex is the wrong cell
                    f("INDEX_NAME", "index", idx, " / ".join(map(str, other_idx)),
                      "ItemKind %s และชื่อ \"%s\" เป็นของ ItemIndex %s แต่ใส่ ItemIndex %s (ซึ่งคือ \"%s\")"
                      % (kind, name, " / ".join(map(str, other_idx)), idx, " / ".join(real[:3])))
                elif kind is not None and kind in kinds:
                    # ItemKind and ItemIndex agree -> the name is the wrong cell
                    f("NAME" if not other_idx else "INDEX_NAME", "name", name, " / ".join(real[:3]),
                      "ItemKind %s กับ ItemIndex %s คือ \"%s\" แต่ชื่อในเอกสารเป็น \"%s\""
                      % (kind, idx, " / ".join(real[:3]), name))
                elif other_idx:
                    f("INDEX_NAME", "index", idx, " / ".join(map(str, other_idx)),
                      "ItemIndex %s ในฐานข้อมูลคือ \"%s\" แต่ชื่อในเอกสาร \"%s\" ใช้ ItemIndex %s — เลขหรือชื่อผิดอย่างใดอย่างหนึ่ง"
                      % (idx, " / ".join(real[:3]), name, " / ".join(map(str, other_idx))))
                else:
                    f("NAME", "name", name, " / ".join(real[:3]),
                      "ชื่อไม่ตรงกับไอเทม ItemIndex %s ในฐานข้อมูล" % idx)
            # ItemKind must be one the database knows for this index
            chaos_ok = False
            ch = chaos_upgrade_in_name(name) or chaos_upgrade_in_name(dname)
            kfx = kind_fields(kind, idx) if kind is not None else None
            if ch and kfx and kfx["upgrade"] == ch[0]:
                base = (kfx["mask"] & ~UPGRADE_BITS)
                chaos_ok = any(kind_fields(k, idx) and (kind_fields(k, idx)["mask"] & ~UPGRADE_BITS) == base for k in kinds)
            if not identity_broken and kind is not None and kinds and kind not in kinds and not chaos_ok:
                kf = kind_fields(kind, idx)
                if kf and kf["mask"] & 0xFFF == 0 and flag_residual(kf["mask"]) in self.residuals:
                    # a clean ItemKind (bind / +N / expiry) we just have not seen for this item yet
                    up_name = upgrade_in_name(name) or upgrade_in_name(dname) or 0
                    lib_bound = {kind_fields(k, idx)["bound"] for k in kinds if kind_fields(k, idx)}
                    lib_upgrade = {kind_fields(k, idx)["upgrade"] for k in kinds if kind_fields(k, idx)}
                    # Dalif 2026-12-14: a +N the library has never seen (Carnelian +18 when it only has
                    # +10 / +15) is its own item, never "use the ItemKind of another +N"
                    new_plus = bool(kf["upgrade"]) and kf["upgrade"] not in lib_upgrade
                    if kf["upgrade"] == up_name and (new_plus or not kf["bound"] or kf["bound"] not in lib_bound):
                        # Dalif 2026-11-13: Trade Yes and Trade No are two different items (same ItemIndex,
                        # different ItemKind); ItemKind = ItemIndex is the tradable one, a named +N is tradable
                        # too -> a version the library does not have yet = a new item to add
                        f("UNKNOWN_ITEM", "kind", kind, "",
                          "ในคลังมี ItemKind %s แต่เอกสารนี้เป็นแบบ%s Trade %s (ItemKind %s) = ไอเทมคนละชิ้น "
                          "ยังไม่มีในคลัง ถ้าถูกต้อง ให้ admin เพิ่มเข้าคลัง"
                          % (" / ".join(map(str, kinds)), " ตีบวก +%d" % kf["upgrade"] if kf["upgrade"] else "",
                             "No (ผูก)" if kf["bound"] else "Yes (เทรดได้)", kind))
                    else:
                        f("KIND_VARIANT", "kind", kind, " / ".join(map(str, kinds)),
                          "ไอเทมนี้ในคลังเคยใช้ ItemKind %s แต่เอกสารนี้เป็นแบบ %s ให้ recheck ว่าตั้งใจ"
                          % (" / ".join(map(str, kinds)), describe_kind(kf)))
                else:
                    # the ItemKind is not this ItemIndex + flags (often copied from the next row). With a +N in
                    # the name, say the exact ItemKind it should be (Dalif 2026-12-21: Minesta's Chaos Fighter
                    # Belt +13 had the Sage Belt's 33665323; it should be 33665322)
                    up_name = upgrade_in_name(name) or upgrade_in_name(dname)
                    votes = Counter()
                    if up_name:
                        for k in kinds:
                            kk = kind_fields(k, idx)
                            if kk and (move is None or kk["bound"] == (move is False)) and not kk["expiry"]:
                                votes[kind_with_upgrade(k, idx, up_name)] += 1
                    top = votes.most_common(2)
                    # one answer, or one the library's other +N versions clearly agree on
                    want = [top[0][0]] if top and (len(top) == 1 or top[0][1] > top[1][1]) else []
                    if len(want) == 1:
                        f("KIND", "kind", kind, str(want[0]),
                          "ItemKind %s ไม่ใช่ของ ItemIndex %s (อาจก๊อปมาจากแถวอื่น) ไอเทมนี้แบบตีบวก +%d Trade %s "
                          "ต้องเป็น ItemKind %s" % (kind, idx, up_name, yn(move is not False), want[0]))
                    else:
                        f("KIND", "kind", kind, " / ".join(map(str, kinds)),
                          "ItemKind ของ ItemIndex %s ในฐานข้อมูลคือ %s" % (idx, " / ".join(map(str, kinds))))
            # Trade must match the library row with the same ItemKind + ItemIndex + ItemOption
            # (Dalif 2026-11-13; "(ผูกมัด)" in the name does not matter)
            same = {c["itemmove"] for c in cands if c["kind"] == kind and (c["option"] == opt or bead)
                    and c["itemmove"] is not None} if kind is not None and opt is not None else set()
            if move is not None and len(same) == 1 and move not in same:
                ref = next(iter(same))
                f("ITEMMOVE", "itemmove", yn(move), yn(ref),
                  "ItemKind %s / ItemIndex %s / ItemOption %s ในคลังเป็น Trade (Itemmove) = %s แต่เอกสารนี้ใส่ %s "
                  "(Trade Yes กับ No เป็นไอเทมคนละชิ้น ItemKind ต้องคนละเลข ถ้าตั้งใจเป็นแบบ Trade %s ต้องแก้ ItemKind)"
                  % (kind, idx, opt, yn(ref), yn(move), yn(move)))
            elif not same and kind is None:
                # without ItemKind fall back to the ItemIndex history; with it, BIND_BIT / TRADE_KIND decide
                ref = db.constant(idx, "itemmove")
                if move is not None and ref is not None and move != ref:
                    f("ITEMMOVE", "itemmove", yn(move), yn(ref),
                      "ไอเทมนี้ในฐานข้อมูลเป็น %s = %s ทุกครั้ง" % (FIELD_LABELS["itemmove"], yn(ref)))
            # new option/duration combination
            if opt is not None and dur is not None and not any(
                    c["option"] == opt and c["duration"] == dur for c in cands):
                f("NEW_VARIANT", "option", opt, "",
                  "ยังไม่เคยมี ItemOption %s + DurationIndex %s สำหรับไอเทมนี้ในฐานข้อมูล (ไม่ได้แปลว่าผิด)" % (opt, dur))

        # 2b. library: the exact same item name (quantity included) is already in the
        # database -> every number should be the same as last time
        out.extend(self._library_diff(r, n, stack, move, name, dname, out))

        # 3. ItemKind is ItemIndex plus flag bits (skip when the identity is already wrong)
        if kind is not None and idx is not None and not any(
                x["code"] in ("INDEX_NAME", "KIND") for x in out):
            mask = kind - idx
            if mask < 0:
                f("KIND_STRUCT", "kind", kind, "",
                  "ItemKind ควรเท่ากับ ItemIndex + flag แต่ %s - %s = %s" % (kind, idx, mask))
            else:
                if mask & 0xFFF or flag_residual(mask) not in self.residuals:
                    f("KIND_FLAG", "kind", kind, "",
                      "ItemKind - ItemIndex = %s (0x%X) ไม่เคยพบใน %s ตรวจว่าก๊อปเลขมาถูกตัวไหม"
                      % (mask, mask, db.game.upper()))
                kf = kind_fields(kind, idx)
                if move is False and mask == 0 and any(x["code"] == "ITEMMOVE" for x in out):
                    pass                                   # already reported against the library row
                elif move is False and mask == 0:
                    # Dalif 2026-11-13: ItemKind = ItemIndex means the item is tradable
                    f("TRADE_KIND", "itemmove", yn(move), "Yes",
                      "ItemKind = ItemIndex (%s) แปลว่าไอเทมเทรดได้ Trade (Itemmove) ต้องเป็น Yes ถ้าตั้งใจให้ผูก "
                      "ItemKind ต้องบวก flag ผูกตัว (+4096)" % idx)
                elif move is not None and kf["bound"] == move:  # bound but movable, or free but No
                    f("BIND_BIT", "itemmove", yn(move), yn(not kf["bound"]),
                      "ItemKind %s flag ผูกตัว (+4096 หรือ +524288) แต่ Trade = %s"
                      % ("มี" if kf["bound"] else "ไม่มี", yn(move)))
                # Chaos Upgrade (N/15): the level must be in ItemKind (confirmed by Dalif -> error)
                chaos = chaos_upgrade_in_name(name) or chaos_upgrade_in_name(dname)
                if chaos:
                    lvl, top = chaos
                    if not 1 <= lvl <= 15 or top != 15:
                        f("CHAOS_UPGRADE", "name", name, "Chaos Upgrade (1–15/15)",
                          "Chaos Upgrade ต้องเป็น 1–15 จาก 15 แต่ชื่อเขียน (%d/%d)" % (lvl, top))
                    elif kf["upgrade"] != lvl:
                        want = kind_with_upgrade(kind, idx, lvl)
                        f("CHAOS_UPGRADE", "kind", kind, want,
                          "ชื่อบอก Chaos Upgrade (%d/15) → ItemKind ควรเป็น %d (ItemIndex %d + ตีบวก %d) "
                          "แต่เอกสารใส่ %d ซึ่งเป็นตีบวก %d" % (lvl, want, idx, lvl, kind, kf["upgrade"]))
                # +N enhancement level lives in ItemKind bits 13-17
                n_name = upgrade_in_name(name) if (kf["upgrade"] and not chaos) else None
                if kf["upgrade"] and n_name is not None and n_name != kf["upgrade"]:
                    f("UPGRADE", "kind", kind, "",
                      "ItemKind บอกตีบวก +%d แต่ชื่อไอเทมเขียน +%d ให้ recheck ItemKind หรือชื่อ"
                      % (kf["upgrade"], n_name))

        # 4. quantity written in the name must match ItemOption for stackable items
        q = qty_in_name(name) or qty_in_name(dname)
        # ItemOption = (value << 16) | count for some items, e.g. Raid Energy Capsule 50/100 x1 = 3276801
        if q is not None and opt is not None and not option_matches_qty(opt, q) and not self.option_is_period(name, dname)                 and not any(x["code"] == "LIBRARY_DIFF" and x["field"] == "ItemOption" for x in out):
            f("QTY_OPTION", "option", opt, q,
              "ชื่อไอเทมบอก x%s แต่ ItemOption = %s — ItemOption ส่วนใหญ่คือจำนวน ให้ recheck" % (q, opt))

        # 5. DurationIndex <-> Period
        if self.option_is_period(name, dname):
            # Blessing Bead (Dalif 2026-11-17): DurationIndex = effect time in the name,
            # ItemOption = ownership period (same code table) -> must match the Period column
            ref = db.durations.get(dur) if dur is not None else None
            tags = TIME_IN_NAME.findall(name + " " + dname)
            times = {period_key(t) for t in tags}
            if ref and times and ref.get("key") not in times:
                f("BEAD_TIME", "duration", dur, "",
                  "ชื่อไอเทมบอกเวลา %s แต่ DurationIndex %s หมายถึง %s (Blessing Bead: DurationIndex = เวลาในชื่อ)"
                  % (", ".join(tags), dur, ref.get("th") or ref.get("period")))
            pref = db.durations.get(opt) if opt is not None else None
            per = text(v.get("period")) if "period" in cols else ""
            if opt is not None and db.durations and pref is None:
                f("OPTION_PERIOD", "option", opt, "",
                  "ItemOption %s ไม่มีในตารางระยะเวลา (Blessing Bead: ItemOption = ระยะเวลาถือครอง)" % opt)
            elif pref and "period" in cols and not per:
                f("NO_PERIOD", "period", "", pref.get("th") or pref.get("period"),
                  "Period ว่าง — Blessing Bead ItemOption %s หมายถึง %s" % (opt, pref.get("th") or pref.get("period")))
            elif pref and per and period_key(per) is not None and period_key(per) != pref.get("key"):
                # (a Period cell holding a bare code such as "10" cannot be compared -> skipped)
                thai = any("฀" <= ch <= "๿" for ch in per)
                want = pref.get("th") if thai and pref.get("th") else pref.get("period")
                match = sorted(k for k, d in db.durations.items() if d.get("key") == period_key(per))
                f("OPTION_PERIOD", "period", per, want,
                  "Blessing Bead ใช้ ItemOption เป็นระยะเวลาถือครอง: ItemOption %s = %s แต่ Period เขียน %s%s"
                  % (opt, want, per, (" (ถ้า %s ถูก ItemOption ต้องเป็น %s)" % (per, match[0])) if match else ""))
        elif dur is not None and "period" in cols:
            per = text(v.get("period"))
            ref = db.durations.get(dur)
            if ref is None:
                if db.durations:
                    f("DURATION_UNKNOWN", "duration", dur, "",
                      "DurationIndex %s ไม่มีในตารางระยะเวลาของ %s" % (dur, db.game.upper()))
            elif per:
                pk = period_key(per)
                # DurationIndex can be the effect time written in the name, e.g.
                # "Blessing Bead (1 Day)" = DurationIndex 9 while Own Period is 7 Days
                in_name = {period_key(t) for t in TIME_IN_NAME.findall(name + " " + dname)}
                if pk != ref.get("key") and ref.get("key") not in in_name:
                    thai = any("฀" <= ch <= "๿" for ch in per)
                    want = (ref.get("th") if thai and ref.get("th") else ref.get("period"))
                    f("PERIOD", "period", per, want,
                      "DurationIndex %s หมายถึง %s แต่ Period เขียน %s และชื่อไอเทมก็ไม่ได้ระบุเวลานี้" % (dur, want, per))
            else:
                f("NO_PERIOD", "period", "", ref.get("th") or ref.get("period"),
                  "Period ว่าง — DurationIndex %s หมายถึง %s" % (dur, ref.get("th") or ref.get("period")))

        # 5b. the library spells this item with its value in brackets -> the document must too
        #     (Dalif 2026-11-12: "Penetration Potion x5" must be "Penetration Potion (100) x5")
        if name and not has_value(name) and idx is not None:
            same = [c for c in db.by_index.get(idx, []) if opt is None or c["option"] == opt]
            want = sorted({c["name"] for c in same if has_value(c["name"])
                           and name_key(without_value(c["name"])) == name_key(name)})
            if want:
                f("NAME_VALUE", "name", name, " / ".join(want[:3]),
                  "ชื่อต้องบอกค่าในวงเล็บ ในคลังเขียนว่า \"%s\"" % want[0])

        # 6. Item Name vs Display Name
        if name and dname and name_key(name) != name_key(dname):
            f("DISPLAY_NAME", "display_name", text(v.get("display_name")), name,
              "Display Name ไม่ตรงกับ Item Name (ไม่นับจำนวน xN)")

        # 7. Amount
        if "amount" in cols and text(v.get("amount")) != "":
            a = to_int(v.get("amount"))
            if a is None or a < 1:
                f("AMOUNT", "amount", v.get("amount"), "เลขจำนวนเต็ม ≥ 1", "Amount ต้องเป็นเลขจำนวนเต็มตั้งแต่ 1")
        return out

    def option_is_period(self, name, dname=""):
        keys = [name_key(name), name_key(dname)]
        return any(k and k.startswith(p) for k in keys for p in self.option_period_keys)

    def _library_diff(self, r, n, stack, move, name, dname, already):
        keys = {full_name_key(name), full_name_key(dname)} - {""}
        lib = [it for k in keys for it in self.db.by_full_name.get(k, [])]
        # bound / tradable and timed / permanent versions are different products
        idx_for_kind = n["index"] if n["index"] is not None else next(
            (it["index"] for it in lib if it["index"] is not None), None)
        kf = kind_fields(n["kind"], idx_for_kind)
        if kf and kf["mask"] & 0xFFF == 0:
            def same_kind(it):
                k2 = kind_fields(it["kind"], it["index"])
                return k2 is None or variant_key(k2) == variant_key(kf)
            lib = [it for it in lib if same_kind(it)]
        if not lib:
            return []
        doc = dict(n, itemmove=move)
        # the same item can live under two numberings that are both still in use (Dalif 2026-11-25:
        # "Epaulet of Undead B3F" 33559523/33555427 and 67113068/67108972): when the library has this
        # name (any quantity, aliases too) on the document's own ItemKind + ItemIndex, the numbers are
        # a known version, not a mistake; the xN in the name vs ItemOption is checked by QTY_OPTION
        known_numbers = False
        if n["kind"] is not None and n["index"] is not None:
            names = {name_key(name), name_key(dname)} - {""}
            known_numbers = any(
                it["kind"] == n["kind"] and names & {name_key(x) for x in
                                                     [it["name"], it["display_name"]] + it.get("aliases", [])}
                for it in self.db.by_index.get(n["index"], []))
        no_qty = qty_in_name(name) is None and qty_in_name(dname) is None
        bead = self.option_is_period(name, dname)
        # Blessing Bead: ItemOption is the ownership period, so Trade must decide the match instead
        fields = ("kind", "index", "duration", "itemmove") if bead else ("kind", "index", "option", "duration")
        if any(all(doc[f] is None or (f == "itemmove" and it[f] is None) or doc[f] == it[f] for f in fields)
               for it in lib):
            return []                      # matches one known version exactly
        done = {x["field"] for x in already if x["severity"] != "info"}
        found = []
        for f in ("index", "kind", "option", "itemmove"):   # duration varies per event (Dalif 2026-11-12)
            if f == "option" and bead:
                continue                   # ownership period, varies per event like DurationIndex
            if known_numbers and (f in ("index", "kind") or (f == "option" and no_qty)):
                continue                   # another numbering of this item that is still in use
            vals = {it[f] for it in lib if it[f] is not None}
            if doc[f] is None or not vals or doc[f] in vals or FIELD_LABELS[f] in done:
                continue
            show = (lambda x: yn(x)) if f == "itemmove" else str
            want = " / ".join(sorted(show(x) for x in vals))
            # history: how often the library saw it, and where (Dalif: say what is normally used)
            seen = sum(it.get("seen", 1) for it in lib)
            src = sorted({s.strip() for it in lib for s in it.get("source", "").replace("harvest:", "").split(",")
                          if s.strip()})
            history = "เคยใช้ %s = %s มาแล้ว %d ครั้ง" % (FIELD_LABELS[f], want, seen)
            if src:
                history += " (เช่น %s)" % ", ".join(src[:2])
            found.append(self._f(r, "LIBRARY_DIFF", f, show(doc[f]), want,
                                 "\"%s\" %s แต่เอกสารนี้ใส่ %s ไม่ตรงกับประวัติ ต้องแก้ หรือถ้าตั้งใจเปลี่ยน ให้ยืนยันกับทีมก่อน"
                                 % (lib[0]["name"], history, show(doc[f]))))
        return found

    def _expected_from_db(self, fld, v):
        idx = to_int(v.get("index"))
        if idx is None and fld == "index":
            hits = self.db.by_name.get(name_key(v.get("name")), [])
            return " / ".join(sorted({str(h["index"]) for h in hits}))
        if idx is not None:
            return " / ".join(map(str, self.db.values(idx, fld)))
        return ""


def new_item_from_row(r):
    """Library record built from a document row (Trade read from the ItemKind bind flag if missing)."""
    v = r["values"]
    item = {
        "kind": to_int(v.get("kind")), "index": to_int(v.get("index")), "option": to_int(v.get("option")),
        "duration": to_int(v.get("duration")),
        "itemmove": None if yes_no(v.get("itemmove")) is None else yn(yes_no(v.get("itemmove"))),
        "name": text(v.get("name")) or text(v.get("display_name")),
        "display_name": display_core(v.get("display_name")) or text(v.get("name")),
        "period": text(v.get("period")),
        "source": "ตรวจเจอใน %s / แถว %s" % (r["sheet"], r["row"]),
    }
    if item["itemmove"] is None:
        kf = kind_fields(item["kind"], item["index"])
        if kf and kf["mask"] & 0xFFF == 0:
            item["itemmove"] = "No" if kf["bound"] else "Yes"
    return item


def summarize(rows, findings):
    by_row = {}
    for fd in findings:
        k = (fd["sheet"], fd["row"])
        rank = {"error": 3, "warn": 2, "info": 1}[fd["severity"]]
        by_row[k] = max(by_row.get(k, 0), rank)
    counts = Counter(fd["severity"] for fd in findings)
    row_status = Counter()
    for r in rows:
        rank = by_row.get((r["sheet"], r["row"]), 0)
        row_status[{3: "error", 2: "warn", 1: "ok", 0: "ok"}[rank]] += 1
    return {
        "rows": len(rows),
        "rows_error": row_status["error"],
        "rows_warn": row_status["warn"],
        "rows_ok": row_status["ok"],
        "errors": counts["error"],
        "warnings": counts["warn"],
        "infos": counts["info"],
        "sheets": sorted({r["sheet"] for r in rows}),
        "packs": len({(r["sheet"], r["pack"]) for r in rows}),
    }
