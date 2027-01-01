```python
import io
import re
from datetime import date, datetime
from xml.sax.saxutils import escape as xml_escape

import pandas as pd
import pdfplumber
import streamlit as st

st.set_page_config(
    page_title="Bank PDF to Tally ERP 9 XML",
    page_icon="🏦",
    layout="wide",
)

# ---------------------------------------------------------------------------
# Helpers: Date & Amount Parsing
# ---------------------------------------------------------------------------
DATE_PATTERNS = [
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%d/%m/%y",
    "%d-%m-%y",
    "%d %b %Y",
    "%d %b %y",
    "%d-%b-%Y",
    "%d-%b-%y",
    "%d %B %Y",
    "%Y-%m-%d",
]

DATE_REGEX = re.compile(
    r"^\s*(\d{1,2}[/\-]\d{1,2}[/\-]\d{2,4}|\d{1,2}[\s\-][A-Za-z]{3,9}[\s\-]\d{2,4}|\d{4}-\d{2}-\d{2})\b"
)


def parse_date(val) -> date | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    s = str(val).strip()
    if not s:
        return None
    # Strip trailing time or extra text
    s = re.split(r"\s{2,}|\n", s)[0].strip()
    m = DATE_REGEX.match(s)
    if m:
        s = m.group(1)
    for fmt in DATE_PATTERNS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def parse_amount(val) -> float:
    if val is None:
        return 0.0
    s = str(val).strip()
    if not s or s in ("-", "--", "NIL", "nil"):
        return 0.0
    # Remove currency symbols, spaces, commas, and Dr/Cr tags
    s = re.sub(r"[₹,\s]", "", s)
    s = re.sub(r"(?i)\b(rs\.?|inr|dr\.?|cr\.?)\b", "", s)
    s = s.replace("(", "-").replace(")", "").strip()
    if not s or s in ("-", "--"):
        return 0.0
    try:
        return abs(float(s))
    except ValueError:
        return 0.0


def normalize_header(h: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(h or "").lower()).strip()


def detect_columns(headers: list[str]) -> dict[str, int | None]:
    col_map = {
        "date": None,
        "narration": None,
        "debit": None,
        "credit": None,
        "amount": None,
        "drcr": None,
    }
    norm = [normalize_header(h) for h in headers]

    for i, h in enumerate(norm):
        if col_map["date"] is None and any(
            k in h for k in ("txn date", "transaction date", "trans date", "date", "value date")
        ):
            if "value" not in h or col_map["date"] is None:
                col_map["date"] = i
        if col_map["narration"] is None and any(
            k in h for k in ("narration", "particular", "description", "details", "remarks", "transaction")
        ):
            if "date" not in h and "id" not in h and "ref" not in h:
                col_map["narration"] = i
        if col_map["debit"] is None and any(
            k in h for k in ("withdrawal", "debit", "dr amt", "paid out", "debit amount")
        ):
            col_map["debit"] = i
        if col_map["credit"] is None and any(
            k in h for k in ("deposit", "credit", "cr amt", "paid in", "credit amount")
        ):
            col_map["credit"] = i
        if col_map["amount"] is None and h in ("amount", "txn amount", "transaction amount", "amt"):
            col_map["amount"] = i
        if col_map["drcr"] is None and h in ("dr cr", "type", "cr dr", "indicator", "txn type"):
            col_map["drcr"] = i

    return col_map


# ---------------------------------------------------------------------------
# PDF Parsing (Table extraction + regex fallback)
# ---------------------------------------------------------------------------
def extract_from_tables(pdf_bytes: bytes) -> list[dict]:
    rows_out = []
    current_map = None

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            tables = page.extract_tables() or []
            for table in tables:
                if not table:
                    continue
                for raw_row in table:
                    if not raw_row or not any(c and str(c).strip() for c in raw_row):
                        continue
                    cleaned = [re.sub(r"\s+", " ", str(c or "")).strip() for c in raw_row]

                    # Detect header row
                    joined_norm = " ".join(normalize_header(c) for c in cleaned)
                    if (
                        ("date" in joined_norm)
                        and any(k in joined_norm for k in ("narration", "particular", "description", "remarks"))
                        and any(k in joined_norm for k in ("withdrawal", "debit", "deposit", "credit", "amount"))
                    ):
                        current_map = detect_columns(cleaned)
                        continue

                    if current_map is None or current_map["date"] is None:
                        continue

                    max_idx = max(i for i in current_map.values() if i is not None)
                    if len(cleaned) <= current_map["date"]:
                        continue

                    txn_date = parse_date(cleaned[current_map["date"]])
                    narration = (
                        cleaned[current_map["narration"]]
                        if current_map["narration"] is not None and current_map["narration"] < len(cleaned)
                        else ""
                    )

                    if txn_date is None:
                        # Handle multi-line wrapped narration inside a table row
                        if rows_out and narration and len(cleaned) <= max_idx + 1:
                            rows_out[-1]["Narration"] = (rows_out[-1]["Narration"] + " " + narration).strip()
                        continue

                    debit = 0.0
                    credit = 0.0

                    if current_map["debit"] is not None and current_map["debit"] < len(cleaned):
                        debit = parse_amount(cleaned[current_map["debit"]])
                    if current_map["credit"] is not None and current_map["credit"] < len(cleaned):
                        credit = parse_amount(cleaned[current_map["credit"]])

                    if debit == 0.0 and credit == 0.0 and current_map["amount"] is not None:
                        if current_map["amount"] < len(cleaned):
                            amt_raw = cleaned[current_map["amount"]]
                            amt_val = parse_amount(amt_raw)
                            drcr_val = ""
                            if current_map["drcr"] is not None and current_map["drcr"] < len(cleaned):
                                drcr_val = cleaned[current_map["drcr"]].upper()
                            if "CR" in drcr_val or "CR" in amt_raw.upper() or "DEP" in drcr_val:
                                credit = amt_val
                            elif "DR" in drcr_val or "DR" in amt_raw.upper() or "WD" in drcr_val:
                                debit = amt_val
                            else:
                                debit = amt_val

                    if debit == 0.0 and credit == 0.0:
                        continue

                    rows_out.append(
                        {
                            "Date": txn_date,
                            "Narration": narration,
                            "Debit": round(debit, 2),
                            "Credit": round(credit, 2),
                        }
                    )
    return rows_out


def extract_from_text_fallback(pdf_bytes: bytes) -> list[dict]:
    """Fallback parser for borderless PDF statements."""
    rows_out = []
    line_pattern = re.compile(
        r"^(\d{1,2}[/\-]\d{1,2}[/\-]\d{2,4}|\d{1,2}[\s\-][A-Za-z]{3}[\s\-]\d{2,4})\s+(.+?)\s+([\d,]+\.\d{2})\s*(?:([\d,]+\.\d{2}))?\s*(?:([\d,]+\.\d{2}))?$"
    )
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            text = page.extract_text() or ""
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                m = line_pattern.match(line)
                if not m:
                    continue
                txn_date = parse_date(m.group(1))
                if not txn_date:
                    continue
                narration = m.group(2).strip()
                nums = [parse_amount(g) for g in (m.group(3), m.group(4), m.group(5)) if g]
                # Heuristic: ignore closing balance when >= 2 numbers exist
                debit = 0.0
                credit = 0.0
                if len(nums) >= 2:
                    amt = nums[0]
                    if re.search(r"(?i)\b(cr|credit|deposit|neft.*in|rtgs.*in|salary|refund)\b", narration):
                        credit = amt
                    else:
                        debit = amt
                elif len(nums) == 1:
                    amt = nums[0]
                    if re.search(r"(?i)\b(cr|credit|deposit)\b", line):
                        credit = amt
                    else:
                        debit = amt
                if debit > 0 or credit > 0:
                    rows_out.append(
                        {
                            "Date": txn_date,
                            "Narration": narration,
                            "Debit": round(debit, 2),
                            "Credit": round(credit, 2),
                        }
                    )
    return rows_out


def parse_bank_pdf(pdf_bytes: bytes) -> pd.DataFrame:
    rows = extract_from_tables(pdf_bytes)
    if not rows:
        rows = extract_from_text_fallback(pdf_bytes)
    if not rows:
        return pd.DataFrame(columns=["Date", "Narration", "Debit", "Credit"])
    df = pd.DataFrame(rows)
    df = df.sort_values("Date").reset_index(drop=True)
    return df


# ---------------------------------------------------------------------------
# Narration Mapping & Tally XML Generation
# ---------------------------------------------------------------------------
def apply_narration_rules(
    df: pd.DataFrame, rules_df: pd.DataFrame, default_ledger: str
) -> pd.DataFrame:
    out = df.copy()
    valid_rules = []
    for _, r in rules_df.iterrows():
        kw = str(r.get("Narration Keyword", "")).strip()
        ledger = str(r.get("Tally Ledger", "")).strip()
        vtype_override = str(r.get("Voucher Type (Optional)", "")).strip()
        if kw and ledger:
            valid_rules.append((kw.lower(), ledger, vtype_override))

    matched_ledgers = []
    voucher_types = []

    for _, row in out.iterrows():
        narr_lower = str(row["Narration"]).lower()
        default_vtype = "Receipt" if row["Credit"] > 0 and row["Debit"] == 0 else "Payment"

        assigned_ledger = default_ledger
        assigned_vtype = default_vtype

        for kw, ledger, vtype_override in valid_rules:
            if kw in narr_lower:
                assigned_ledger = ledger
                if vtype_override in ("Payment", "Receipt", "Contra"):
                    assigned_vtype = vtype_override
                elif ledger.lower() == "cash":
                    assigned_vtype = "Contra"
                break

        matched_ledgers.append(assigned_ledger)
        voucher_types.append(assigned_vtype)

    out["Tally Ledger"] = matched_ledgers
    out["Voucher Type"] = voucher_types
    return out


def generate_tally_xml(
    df: pd.DataFrame,
    bank_ledger: str,
    company_name: str = "",
) -> str:
    bank_esc = xml_escape(bank_ledger.strip())
    company_tag = (
        f"\n        <SVCURRENTCOMPANY>{xml_escape(company_name.strip())}</SVCURRENTCOMPANY>"
        if company_name.strip()
        else ""
    )

    vouchers_xml = []
    for idx, row in df.iterrows():
        txn_date = row["Date"]
        if isinstance(txn_date, (datetime, date)):
            date_str = txn_date.strftime("%Y%m%d")
        else:
            parsed = parse_date(txn_date)
            date_str = parsed.strftime("%Y%m%d") if parsed else ""

        debit = float(row.get("Debit") or 0.0)
        credit = float(row.get("Credit") or 0.0)
        amt = debit if debit > 0 else credit
        if amt <= 0 or not date_str:
            continue

        narration = xml_escape(str(row.get("Narration", "")).strip())
        party_ledger = xml_escape(str(row.get("Tally Ledger", "Suspense A/c")).strip() or "Suspense A/c")
        vtype = str(row.get("Voucher Type", "Payment")).strip()
        if vtype not in ("Payment", "Receipt", "Contra"):
            vtype = "Receipt" if credit > 0 else "Payment"

        # In Tally ERP 9 XML:
        # Debit entry  -> ISDEEMEDPOSITIVE=Yes, AMOUNT = negative
        # Credit entry -> ISDEEMEDPOSITIVE=No,  AMOUNT = positive
        is_withdrawal = debit > 0

        if is_withdrawal:
            # Money paid out: Dr Party/Expense, Cr Bank
            dr_ledger, cr_ledger = party_ledger, bank_esc
        else:
            # Money received: Dr Bank, Cr Party/Income
            dr_ledger, cr_ledger = bank_esc, party_ledger

        amt_str = f"{amt:.2f}"
        vch_no = f"BNK-{date_str}-{idx + 1}"

        vouchers_xml.append(
            f"""        <TALLYMESSAGE xmlns:UDF="TallyUDF">
          <VOUCHER VCHTYPE="{vtype}" ACTION="Create">
            <DATE>{date_str}</DATE>
            <EFFECTIVEDATE>{date_str}</EFFECTIVEDATE>
            <VOUCHERTYPENAME>{vtype}</VOUCHERTYPENAME>
            <VOUCHERNUMBER>{vch_no}</VOUCHERNUMBER>
            <NARRATION>{narration}</NARRATION>
            <PARTYLEDGERNAME>{party_ledger}</PARTYLEDGERNAME>
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>{dr_ledger}</LEDGERNAME>
              <ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>
              <AMOUNT>-{amt_str}</AMOUNT>
            </ALLLEDGERENTRIES.LIST>
            <ALLLEDGERENTRIES.LIST>
              <LEDGERNAME>{cr_ledger}</LEDGERNAME>
              <ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>
              <AMOUNT>{amt_str}</AMOUNT>
            </ALLLEDGERENTRIES.LIST>
          </VOUCHER>
        </TALLYMESSAGE>"""
        )

    body = "\n".join(vouchers_xml)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Import Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <IMPORTDATA>
      <REQUESTDESC>
        <REPORTNAME>Vouchers</REPORTNAME>
        <STATICVARIABLES>{company_tag}
          <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
        </STATICVARIABLES>
      </REQUESTDESC>
      <REQUESTDATA>
{body}
      </REQUESTDATA>
    </IMPORTDATA>
  </BODY>
</ENVELOPE>
"""


# ---------------------------------------------------------------------------
# Sidebar Configuration
# ---------------------------------------------------------------------------
st.title("Bank Statement PDF to Tally ERP 9 XML")
st.caption(
    "Upload a bank statement PDF, filter by date range, map narration keywords to Tally ledgers, and download an ERP 9 compatible XML file."
)

with st.sidebar:
    st.header("Tally Settings")
    bank_ledger_name = st.text_input(
        "Bank Ledger Name (exact Tally name)",
        value="HDFC Bank",
        help="Must match the Bank Ledger name created in Tally ERP 9.",
    )
    default_ledger_name = st.text_input(
        "Default Ledger (if no narration match)",
        value="Suspense A/c",
        help="Used for any transaction whose narration does not match your rules.",
    )
    company_name = st.text_input(
        "Company Name (optional)",
        value="",
        help="Leave blank to import into whichever company is currently open in Tally ERP 9.",
    )
    st.divider()
    st.markdown(
        "**How to import in Tally ERP 9:**\n"
        "1. Open your company in Tally ERP 9.\n"
        "2. Go to **Gateway of Tally → Import Data → Vouchers**.\n"
        "3. Paste the downloaded XML file path and press Enter."
    )

# ---------------------------------------------------------------------------
# Option 1: PDF Upload
# ---------------------------------------------------------------------------
st.subheader("1. Upload Bank Statement PDF")
uploaded_pdf = st.file_uploader(
    "Choose a bank statement PDF",
    type=["pdf"],
    help="Text-based PDF statements (HDFC, ICICI, SBI, Axis, Kotak, etc.). Scanned image PDFs require OCR first.",
)

# ---------------------------------------------------------------------------
# Option 3: Narration-to-Ledger Mapping Rules (persisted in session state)
# ---------------------------------------------------------------------------
st.subheader("2. Narration-to-Ledger Mapping Rules")
st.write(
    "If a bank narration contains a keyword below (case-insensitive), the entry is automatically posted to that Tally Ledger account."
)

if "rules_df" not in st.session_state:
    st.session_state.rules_df = pd.DataFrame(
        [
            {"Narration Keyword": "SALARY", "Tally Ledger": "Salary A/c", "Voucher Type (Optional)": "Payment"},
            {"Narration Keyword": "RENT", "Tally Ledger": "Office Rent", "Voucher Type (Optional)": "Payment"},
            {"Narration Keyword": "ATM", "Tally Ledger": "Cash", "Voucher Type (Optional)": "Contra"},
            {"Narration Keyword": "INTEREST", "Tally Ledger": "Bank Interest Received", "Voucher Type (Optional)": "Receipt"},
        ]
    )

rules_col1, rules_col2 = st.columns([3, 1])
with rules_col2:
    uploaded_rules = st.file_uploader("Load Rules CSV (optional)", type=["csv"], key="rules_csv")
    if uploaded_rules is not None:
        try:
            loaded = pd.read_csv(uploaded_rules)
            required_cols = {"Narration Keyword", "Tally Ledger"}
            if required_cols.issubset(set(loaded.columns)):
                if "Voucher Type (Optional)" not in loaded.columns:
                    loaded["Voucher Type (Optional)"] = ""
                st.session_state.rules_df = loaded[
                    ["Narration Keyword", "Tally Ledger", "Voucher Type (Optional)"]
                ].fillna("")
                st.success("Loaded mapping rules from CSV.")
            else:
                st.error("CSV must have columns: Narration Keyword, Tally Ledger")
        except Exception as e:
            st.error(f"Could not read CSV: {e}")

with rules_col1:
    edited_rules = st.data_editor(
        st.session_state.rules_df,
        num_rows="dynamic",
        use_container_width=True,
        column_config={
            "Narration Keyword": st.column_config.TextColumn("Narration Keyword (e.g. Party Name)"),
            "Tally Ledger": st.column_config.TextColumn("Tally Ledger Account"),
            "Voucher Type (Optional)": st.column_config.SelectboxColumn(
                "Voucher Type (Optional)",
                options=["", "Payment", "Receipt", "Contra"],
            ),
        },
        key="rules_editor",
    )
    st.session_state.rules_df = edited_rules

st.download_button(
    "Download Rules as CSV",
    data=st.session_state.rules_df.to_csv(index=False).encode("utf-8"),
    file_name="narration_ledger_rules.csv",
    mime="text/csv",
)

# ---------------------------------------------------------------------------
# Process Uploaded PDF + Option 2: Date Range Filter
# ---------------------------------------------------------------------------
if uploaded_pdf is None:
    st.info("Upload a bank statement PDF above to extract transactions and generate Tally XML.")
    st.stop()

pdf_bytes = uploaded_pdf.getvalue()
raw_df = parse_bank_pdf(pdf_bytes)

if raw_df.empty:
    st.error(
        "No transactions could be extracted from this PDF. Make sure it is a text-based PDF (not a scanned image) with date, narration, and debit/credit columns."
    )
    st.stop()

min_date = raw_df["Date"].min()
max_date = raw_df["Date"].max()

st.subheader("3. Select Date Range to Convert")
dcol1, dcol2 = st.columns(2)
with dcol1:
    from_date = st.date_input("From Date", value=min_date, min_value=min_date, max_value=max_date)
with dcol2:
    to_date = st.date_input("To Date", value=max_date, min_value=min_date, max_value=max_date)

if from_date > to_date:
    st.warning("From Date cannot be after To Date.")
    st.stop()

filtered_df = raw_df[(raw_df["Date"] >= from_date) & (raw_df["Date"] <= to_date)].reset_index(drop=True)

if filtered_df.empty:
    st.warning("No transactions found in the selected date range.")
    st.stop()

mapped_df = apply_narration_rules(filtered_df, st.session_state.rules_df, default_ledger_name)

# ---------------------------------------------------------------------------
# Preview & Manual Review
# ---------------------------------------------------------------------------
st.subheader("4. Review Mapped Entries & Export XML")
m1, m2, m3 = st.columns(3)
m1.metric("Entries Selected", len(mapped_df))
m2.metric("Total Withdrawals (Dr)", f"₹ {mapped_df['Debit'].sum():,.2f}")
m3.metric("Total Deposits (Cr)", f"₹ {mapped_df['Credit'].sum():,.2f}")

st.caption("You can edit any row's **Tally Ledger** or **Voucher Type** directly below before downloading the XML.")

final_df = st.data_editor(
    mapped_df,
    use_container_width=True,
    hide_index=True,
    disabled=["Date", "Debit", "Credit"],
    column_config={
        "Date": st.column_config.DateColumn("Date", format="DD/MM/YYYY"),
        "Narration": st.column_config.TextColumn("Narration", width="large"),
        "Debit": st.column_config.NumberColumn("Debit (Dr)", format="%.2f"),
        "Credit": st.column_config.NumberColumn("Credit (Cr)", format="%.2f"),
        "Tally Ledger": st.column_config.TextColumn("Tally Ledger"),
        "Voucher Type": st.column_config.SelectboxColumn(
            "Voucher Type",
            options=["Payment", "Receipt", "Contra"],
        ),
    },
    key="final_entries_editor",
)

xml_output = generate_tally_xml(
    final_df,
    bank_ledger=bank_ledger_name,
    company_name=company_name,
)

file_label = f"tally_vouchers_{from_date.strftime('%Y%m%d')}_to_{to_date.strftime('%Y%m%d')}.xml"

st.download_button(
    label="Download Tally ERP 9 XML",
    data=xml_output.encode("utf-8"),
    file_name=file_label,
    mime="application/xml",
    type="primary",
)

with st.expander("Preview Generated XML"):
    st.code(xml_output[:5000] + ("\n<!-- ... truncated in preview ... -->" if len(xml_output) > 5000 else ""), language="xml")
```
