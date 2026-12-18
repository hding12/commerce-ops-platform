"""Read Chilean DTE totals only. Never persist a document, identifier or recipient."""
import re
from decimal import Decimal
from xml.etree import ElementTree as ET

from commerce_ops.application.finance.monthly import amount


def parse_dte(raw, kind, expected):
    if len(raw) > 1_000_000 or b"\x00" in raw or b"<!" in raw:
        raise ValueError("unsafe_document")
    root = ET.fromstring(raw)
    for node in root.iter():
        node.tag = node.tag.split("}")[-1]
    header, = root.iter("Encabezado")
    code = header.findtext("IdDoc/TipoDTE")
    if code not in (("33", "39") if kind == "BILL" else ("61",)):
        raise ValueError("wrong_document")
    totals, = header.findall("Totales")
    def value(key):
        n = amount(totals.findtext(key, "0" if key == "MntExe" else None))
        if n is None or n < 0 or n != n.to_integral_value():
            raise ValueError("invalid_amount")
        return n
    net, tax, exempt, gross = map(value, ("MntNeto", "IVA", "MntExe", "MntTotal"))
    if net + tax + exempt != gross or abs(gross - expected) > Decimal("0.5"):
        raise ValueError("unbalanced_document")
    return net, tax, exempt, gross


def collect(reader, run, seller, month, amounts):
    totals = [Decimal(0)] * 4
    taxes = {}
    seen = set()
    for kind in ("BILL", "CREDIT_NOTE"):
        target = amount(amounts[kind]["total"])
        if target is None:
            raise ValueError("missing_total")
        if not target:
            taxes[kind] = "0"
            continue
        data = reader._get(run, f"/billing/integration/periods/key/{month}-01/documents",
                           {"group": "ML", "document_type": kind})
        rows = data["results"]
        if not rows or len(rows) != data["total"] or len(rows) > 12:
            raise ValueError("partial_documents")
        total = tax = Decimal(0)
        for row in rows:
            key = (kind, str(row["id"]))
            if (key in seen or row["site_id"] != "MLC" or row["currency_id"] != "CLP"
                    or str(row["user_id"]) != seller or row["document_type"] != kind):
                raise ValueError("document_identity")
            seen.add(key)
            expected = amount(row["amount"])
            if expected is None:
                raise ValueError("missing_amount")
            total += abs(expected)
            for entry in reversed(row["files"]):
                fid = str(entry["file_id"])
                if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{2,255}", fid):
                    raise ValueError("invalid_file_id")
                raw = reader._get(run, "/billing/integration/legal_document/" + fid, binary=True)
                if raw.startswith(b"%PDF"):
                    continue
                values = parse_dte(raw, kind, abs(expected))
                tax += values[1]
                for i, v in enumerate(values):
                    totals[i] += v if kind == "BILL" else -v
                break
            else:
                raise ValueError("missing_xml")
        if total != abs(target):
            raise ValueError("period_total")
        taxes[kind] = str(tax)
    return dict(net=str(totals[0]), iva=str(totals[1]), exempt=str(totals[2]),
                gross=str(totals[3]), billed=taxes["BILL"], credited=taxes["CREDIT_NOTE"])
