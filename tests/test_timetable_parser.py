import io
import unittest

from timetable_parser import (
    AI_CONVERSION_PROMPT,
    build_bell_schedule_from_periods,
    build_elective_option_entries,
    parse_ai_json_timetable,
    parse_bell_periods_text,
    parse_period_and_time,
    parse_timetable_pdf,
    parse_timetable_tables,
    resolve_template_with_electives,
)


def _build_minimal_pdf_with_text(lines: list[str]) -> bytes:
    """Create a tiny valid single-page PDF containing plain text for pdfplumber smoke tests."""
    content_ops = ["BT", "/F1 10 Tf", "50 750 Td"]
    for idx, line in enumerate(lines):
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        if idx == 0:
            content_ops.append(f"({escaped}) Tj")
        else:
            content_ops.append(f"0 -14 Td ({escaped}) Tj")
    content_ops.append("ET")
    return _build_single_page_pdf(content_ops)


def _build_single_page_pdf(content_ops: list[str]) -> bytes:
    stream_bytes = "\n".join(content_ops).encode("latin-1", errors="replace")

    objects = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream_bytes)} >> stream\n".encode("ascii") + stream_bytes + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]

    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(buf.tell())
        buf.write(obj)
    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        buf.write(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.write(f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return buf.getvalue()


class TestTimetableParser(unittest.TestCase):
    def test_glued_period_and_time_normalization(self) -> None:
        self.assertEqual(parse_period_and_time("108:30-09:15"), (1, "08:30-09:15"))
        self.assertEqual(parse_period_and_time("P2\n09:3010:15"), (2, "09:30-10:15"))
        self.assertEqual(parse_period_and_time("P2\n09:3009:15"), (2, ""))
        self.assertEqual(parse_period_and_time("3\n10:20\n-\n11:05"), (3, "10:20-11:05"))
        self.assertEqual(parse_period_and_time("Recess 09:15-09:30"), (None, ""))
        self.assertEqual(parse_period_and_time("Lunch 12:50-13:55"), (None, ""))

    def test_dirty_table_parsing_and_special_room_override_preservation(self) -> None:
        main_table = [
            ["Period / Time", "Day 1", "Day 2", "Day 3"],
            ["108:30-09:15", "Elective 1\nCHEM: R302", "CS\nT04\nR301", "ENG\nT02\nR301"],
            ["Recess\n09:15-09:30", "Break", "Break", "Break"],
            ["2\n09:3010:15", "ENG", "Elective 1", "PE"],
            # Split sub-row without period/time (teacher/room split vertically)
            ["", "T02\nR301", "", "T08/T10\nPLGR"],
            ["3\n10:20-11:05", "ENGO\nT02/T09\nR301/R501", "MATH\nT03\nR301", "CHIN\nT01\nR301"],
            ["Lunch 12:50-13:55", "Lunch", "Lunch", "Lunch"],
        ]
        legend_table = [
            ["Group", "Subject", "Teacher", "Room"],
            ["Elective 1", "CHEM", "T05", "C.LAB"],
            ["Elective 1", "PHY", "T09", "P.LAB"],
        ]

        parsed = parse_timetable_tables(
            [main_table, legend_table],
            full_text="Class: 4A\nHomeroom: R301",
        )
        self.assertTrue(parsed["ok"])
        tpl = parsed["template"]
        self.assertEqual(tpl["class_name"], "4A")
        self.assertEqual(tpl["homeroom"], "R301")
        self.assertIn("Elective 1", tpl["elective_groups"])

        # Resolve with CHEM -> Day 1 P1 MUST keep R302 override, Day 2 P2 MUST use C.LAB!
        resolved = resolve_template_with_electives(tpl, {"Elective 1": "CHEM"})
        d1_p1 = resolved["cycle_days"]["1"][0]
        d2_p2 = resolved["cycle_days"]["2"][1]
        self.assertEqual(d1_p1["subject"], "CHEM")
        self.assertEqual(d1_p1["room"], "R302")
        self.assertEqual(d1_p1["teacher"], "T05")
        self.assertEqual(d2_p2["subject"], "CHEM")
        self.assertEqual(d2_p2["room"], "C.LAB")

        # Dual teacher / dual room preserved on ENGO & PE
        d1_p3 = resolved["cycle_days"]["1"][2]
        self.assertEqual(d1_p3["subject"], "ENGO")
        self.assertEqual(d1_p3["teacher"], "T02/T09")
        self.assertEqual(d1_p3["room"], "R301/R501")

        d3_p2 = resolved["cycle_days"]["3"][1]
        self.assertEqual(d3_p2["subject"], "PE")
        self.assertEqual(d3_p2["teacher"], "T08/T10")
        self.assertEqual(d3_p2["room"], "PLGR")
        self.assertIn("體育課", resolved["day_tips"]["3"])

    def test_low_confidence_image_like_pdf_guides_to_track_b(self) -> None:
        pdf_bytes = _build_minimal_pdf_with_text(["Scanned Image Placeholder"])
        res = parse_timetable_pdf(pdf_bytes)
        self.assertFalse(res["ok"])
        self.assertIn("免費 AI 轉 JSON", res["error"])

    def test_track_b_ai_json_parser_with_fences_and_overrides(self) -> None:
        raw_ai = """```json
        {
          "class_name": "5B",
          "homeroom": "R402",
          "cycle_length": 6,
          "elective_groups": {
            "Elective 1": [
              {"subject": "CHEM", "teacher": "T05", "room": "C.LAB"},
              {"subject": "BIO", "teacher": "T12", "room": "B.LAB"}
            ]
          },
          "grid": {
            "1": [
              {"period": 1, "subject": "Elective 1", "room_override": {"CHEM": "R402"}},
              {"period": 2, "subject": "ENG", "teacher": "T02", "room": "R402"}
            ],
            "2": [
              {"period": 1, "subject": "Elective 1"},
              {"period": 2, "subject": "MATH", "teacher": "T03", "room": "R402"}
            ]
          }
        }
        ```"""
        parsed = parse_ai_json_timetable(raw_ai)
        self.assertTrue(parsed["ok"])
        resolved = resolve_template_with_electives(parsed["template"], {"Elective 1": "CHEM"})
        self.assertEqual(resolved["cycle_days"]["1"][0]["room"], "R402")
        self.assertEqual(resolved["cycle_days"]["2"][0]["room"], "C.LAB")

        bad = parse_ai_json_timetable("{not valid json")
        self.assertFalse(bad["ok"])
        self.assertIn("JSON 格式有誤", bad["error"])

    def test_single_line_dual_teacher_room_dot_time_and_day_key_variants(self) -> None:
        self.assertEqual(parse_period_and_time("1\n8.30-9.15"), (1, "08:30-09:15"))
        main_table = [
            ["Period", "Day 1", "Day 2", "Day 3"],
            ["1\n8.30-9.15", "ENGO T02/T09 R301/R501", "ENG T02 R301", "CHIN T01 R301"],
            ["2\n9.30-10.15", "MATH T03 R301", "CS T04 R301", "PE T08/T10 PLGR"],
        ]
        parsed = parse_timetable_tables([main_table], full_text="Class: 4A\nHomeroom: R301")
        self.assertTrue(parsed["ok"])
        d1_p1 = parsed["template"]["grid"]["1"][0]
        self.assertEqual(d1_p1["subject"], "ENGO")
        self.assertEqual(d1_p1["teacher"], "T02/T09")
        self.assertEqual(d1_p1["room"], "R301/R501")

        ai_variant = parse_ai_json_timetable(
            '{"class_name": "4C", "grid": {"Day 1": [{"period": 1, "subject": "ENG"}], "D2": [{"period": 1, "subject": "MATH"}]}}'
        )
        self.assertTrue(ai_variant["ok"])
        self.assertIn("1", ai_variant["template"]["grid"])
        self.assertIn("2", ai_variant["template"]["grid"])

    def test_multi_class_same_subject_electives_disambiguated_and_resolved(self) -> None:
        main_table = [
            ["Period", "Day 1", "Day 2", "Day 3"],
            ["1\n08:30-09:15", "Elective 1\nCHEM: R302", "Elective 1", "CHIN T01 R301"],
            ["2\n09:30-10:15", "ENG T02 R301", "MATH T03 R301", "CS T04 R301"],
        ]
        legend_table = [
            ["Group", "Subject", "Teacher", "Room"],
            ["Elective 1", "CHEM", "T05", "C.LAB1"],
            ["Elective 1", "CHEM", "T12", "C.LAB2"],
            ["Elective 1", "PHY", "T08", "P.LAB"],
        ]
        parsed = parse_timetable_tables([main_table, legend_table], full_text="Class: 4A\nHomeroom: R301")
        self.assertTrue(parsed["ok"])
        tpl = parsed["template"]
        entries = build_elective_option_entries(tpl["elective_groups"]["Elective 1"])
        self.assertEqual([e["option_id"] for e in entries], ["CHEM#1", "CHEM#2", "PHY"])

        res1 = resolve_template_with_electives(tpl, {"Elective 1": "CHEM#1"})
        self.assertEqual(res1["electives_summary"], "CHEM")
        self.assertEqual(res1["cycle_days"]["1"][0]["teacher"], "T05")
        self.assertEqual(res1["cycle_days"]["1"][0]["room"], "R302")
        self.assertEqual(res1["cycle_days"]["2"][0]["room"], "C.LAB1")

        res2 = resolve_template_with_electives(tpl, {"Elective 1": "CHEM#2"})
        self.assertEqual(res2["electives_summary"], "CHEM")
        self.assertEqual(res2["cycle_days"]["1"][0]["teacher"], "T12")
        self.assertEqual(res2["cycle_days"]["1"][0]["room"], "R302")
        self.assertEqual(res2["cycle_days"]["2"][0]["room"], "C.LAB2")

    def test_ai_json_rejects_out_of_bounds_period_and_non_numeric_cycle_length(self) -> None:
        bad_period = parse_ai_json_timetable('{"grid": {"1": [{"period": 830, "subject": "ENG"}]}}')
        self.assertFalse(bad_period["ok"])
        self.assertIn("1 到 16", bad_period["error"])

        bad_cycle = parse_ai_json_timetable(
            '{"cycle_length": "six", "grid": {"1": [{"period": 1, "subject": "ENG"}]}}'
        )
        self.assertFalse(bad_cycle["ok"])
        self.assertIn("cycle_length", bad_cycle["error"])

    def test_time_only_rows_horizontal_elective_columns_and_space_room_override(self) -> None:
        main_table = [
            ["Period", "Day 1", "Day 2", "Day 3"],
            ["08:00-08:30", "Assembly", "Assembly", "Assembly"],
            ["08:30-09:15", "Elective 1\nCHEM R302", "CS\nT04\nR301", "RME\nT07\nR301"],
            ["09:15-09:30", "Recess", None, None],
            ["09:30-10:15", "ENG\nT02\nR301", "Elective 1\nBIO R302", "Elective 2"],
            ["10:15-10:20", "Break", None, None],
            ["10:20-11:05", "MATH\nT03\nR301", "Elective 2", "CHIN\nT01\nR301"],
        ]
        horiz_legend = [
            ["Elective 1", "Elective 2"],
            [
                "BIO/CHEM/ERS\nT09/T05/T10\nB.LAB/C.LAB/R303",
                "CHEM/ICT/PHY\nT05/T06/T08\nC.LAB/COMP/P.LAB",
            ],
        ]
        parsed = parse_timetable_tables(
            [main_table, horiz_legend],
            full_text="EXAMPLE SECONDARY SCHOOL\n4A  TEACHER SAMPLE  R301",
        )
        self.assertTrue(parsed["ok"])
        tpl = parsed["template"]
        self.assertEqual(tpl["class_name"], "4A")
        self.assertEqual(tpl["homeroom"], "R301")
        self.assertEqual(
            [o["subject"] for o in tpl["elective_groups"]["Elective 1"]],
            ["BIO", "CHEM", "ERS"],
        )
        self.assertEqual(
            [o["subject"] for o in tpl["elective_groups"]["Elective 2"]],
            ["CHEM", "ICT", "PHY"],
        )
        self.assertEqual([it["period"] for it in tpl["grid"]["1"]], [1, 2, 3])
        self.assertEqual(tpl["bell_schedule"]["regular"]["periods"]["1"], "08:30-09:15")
        self.assertEqual(tpl["bell_schedule"]["regular"]["periods"]["3"], "10:20-11:05")

        resolved = resolve_template_with_electives(tpl, {"Elective 1": "CHEM", "Elective 2": "ICT"})
        self.assertEqual(resolved["cycle_days"]["1"][0]["subject"], "CHEM")
        self.assertEqual(resolved["cycle_days"]["1"][0]["room"], "R302")
        self.assertEqual(resolved["cycle_days"]["2"][2]["subject"], "ICT")
        self.assertEqual(resolved["cycle_days"]["2"][2]["room"], "COMP")

    def test_strip_code_fences_extracts_fenced_json_with_preface(self) -> None:
        raw = '以下是轉換結果：\n```json\n{"grid":{"1":[{"period":1,"subject":"ENG"}]}}\n```'
        parsed = parse_ai_json_timetable(raw)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["template"]["grid"]["1"][0]["subject"], "ENG")

    def test_custom_bell_schedule_builder_and_ai_json_bell_integration(self) -> None:
        self.assertLessEqual(len(AI_CONVERSION_PROMPT), 2000)

        # Non-standard 8-period school: starts 08:10, lunch between P5 & P6, dismissal 15:15, compressed ends 12:35
        reg_txt = "08:10-08:45\n08:45-09:20\n09:35-10:10\n10:10-10:45\n11:00-11:35\n12:55-13:45\n13:50-14:30\n14:35-15:15"
        cmp_txt = "08:10-08:40, 08:40-09:10, 09:25-09:55, 09:55-10:25, 10:40-11:10, 11:10-11:40, 11:55-12:15, 12:15-12:35"
        reg_map = parse_bell_periods_text(reg_txt)
        cmp_map = parse_bell_periods_text(cmp_txt)
        bell = build_bell_schedule_from_periods(reg_map, cmp_map)

        self.assertEqual(bell["regular"]["dismissal_hm"], [15, 15])
        self.assertEqual(bell["regular"]["afternoon_start_period"], 6)
        self.assertIn("08:10–11:35", bell["regular"]["morning_label"])
        self.assertIn("12:55–15:15", bell["regular"]["afternoon_label"])
        self.assertEqual(bell["compressed"]["dismissal_hm"], [12, 35])
        self.assertEqual(len(bell["compressed"]["sections"]), 4)
        self.assertIn("12:35", bell["compressed"]["summary_note"])

        # Track B AI JSON with compact "bell" field applies real school times directly
        ai_json = (
            '{"class_name":"4A","cycle_length":6,'
            '"bell":{"regular":{"1":"08:10-08:50","2":"08:55-09:35","3":"10:50-11:30"},'
            '"compressed":{"1":"08:10-08:40","2":"08:40-09:10","3":"09:25-09:55"}},'
            '"grid":{"1":[{"period":1,"subject":"ENG"},{"period":2,"subject":"MATH"},{"period":3,"subject":"CS"}]}}'
        )
        parsed = parse_ai_json_timetable(ai_json)
        self.assertTrue(parsed["ok"])
        tpl = parsed["template"]
        self.assertTrue(tpl["bell_from_source"])
        self.assertEqual(tpl["bell_schedule"]["regular"]["dismissal_hm"], [11, 30])
        self.assertEqual(tpl["bell_schedule"]["regular"]["afternoon_start_period"], 3)
        self.assertEqual(tpl["bell_schedule"]["compressed"]["dismissal_hm"], [9, 55])

        # Track A PDF parser builds real dismissal_hm from parsed PDF rows instead of hk_7p defaults
        pdf_tbl = [
            ["Period", "Day 1", "Day 2", "Day 3"],
            ["08:10-08:50", "ENG\nT02\nR301", "MATH\nT03\nR301", "CS\nT04\nR301"],
            ["08:55-09:35", "CHIN\nT01\nR301", "ENG\nT02\nR301", "MATH\nT03\nR301"],
        ]
        pdf_res = parse_timetable_tables([pdf_tbl], full_text="Class: 4A\nHomeroom: R301")
        self.assertTrue(pdf_res["ok"])
        self.assertTrue(pdf_res["template"]["bell_from_source"])
        self.assertEqual(pdf_res["template"]["bell_schedule"]["regular"]["dismissal_hm"], [9, 35])
        self.assertIn("08:10–09:35", pdf_res["template"]["bell_schedule"]["regular"]["morning_label"])
        self.assertEqual(pdf_res["template"]["bell_schedule"]["compressed"], {})

    def test_chinese_roman_alpha_headers_and_transposed_landscape_pdf(self) -> None:
        # 1. Chinese cycle headers (第一日 / 第二日 / 第三日)
        zh_tbl = [
            ["節次", "第一日", "第二日", "第三日"],
            ["1\n08:30-09:15", "CHIN\nT01\nR301", "ENG\nT02\nR301", "MATH\nT03\nR301"],
            ["2\n09:15-10:00", "MATH\nT03\nR301", "CHIN\nT01\nR301", "ENG\nT02\nR301"],
        ]
        zh_res = parse_timetable_tables([zh_tbl], full_text="班別: 4A\n班房: R301")
        self.assertTrue(zh_res["ok"])
        self.assertEqual(zh_res["template"]["cycle_length"], 3)
        self.assertEqual(zh_res["template"]["grid"]["1"][0]["subject"], "CHIN")
        self.assertEqual(zh_res["template"]["grid"]["3"][1]["subject"], "ENG")

        # 2. Roman numeral headers (Day I..IV)
        rom_tbl = [
            ["Period", "Day I", "Day II", "Day III", "Day IV"],
            ["P1 08:20-09:00", "ENG", "MATH", "CHIN", "CS"],
            ["P2 09:00-09:40", "MATH", "CHIN", "CS", "ENG"],
        ]
        rom_res = parse_timetable_tables([rom_tbl])
        self.assertTrue(rom_res["ok"])
        self.assertEqual(rom_res["template"]["cycle_length"], 4)
        self.assertEqual(rom_res["template"]["grid"]["4"][0]["subject"], "CS")

        # 3. Transposed landscape table (Days down left column, Periods across top row)
        landscape_tbl = [
            ["Day / Period", "P1\n08:30-09:15", "P2\n09:15-10:00", "P3\n10:20-11:05"],
            ["Day A", "ENG\nT02\nR301", "MATH\nT03\nR301", "PE\nT10\nGYM"],
            ["Day B", "CHIN\nT01\nR301", "ENG\nT02\nR301", "CHEM\nT05\nC.LAB"],
            ["Day C", "MATH\nT03\nR301", "CS\nT04\nR301", "ICT\nT06\nCOMP"],
        ]
        land_res = parse_timetable_tables([landscape_tbl], full_text="Class: 5A\nHomeroom: R301")
        self.assertTrue(land_res["ok"])
        self.assertEqual(land_res["template"]["cycle_length"], 3)
        self.assertEqual(land_res["template"]["grid"]["1"][2]["subject"], "PE")
        self.assertEqual(land_res["template"]["grid"]["2"][2]["room"], "C.LAB")
        self.assertEqual(land_res["template"]["grid"]["3"][2]["subject"], "ICT")
        self.assertEqual(land_res["template"]["bell_schedule"]["regular"]["dismissal_hm"], [11, 5])

    def test_wave7_wave8_parser_regressions(self) -> None:
        from timetable_parser import (
            _extract_inline_room_overrides,
            _parse_elective_legend_table,
            build_elective_option_entries,
            normalize_time_range,
            parse_bell_periods_text,
        )

        # Full-width digits, AM/PM, 12:xx->1:xx rollover, and inverted/invalid rejection
        self.assertEqual(normalize_time_range("０８：３０～０９：１５"), "08:30-09:15")
        self.assertEqual(normalize_time_range("12:40-1:25"), "12:40-13:25")
        self.assertEqual(normalize_time_range("1:30pm to 2:15pm"), "13:30-14:15")
        self.assertEqual(normalize_time_range("10:00-09:00"), "")
        self.assertEqual(normalize_time_range("25:00-26:00"), "")
        self.assertEqual(parse_period_and_time("第一節 08:30-09:15 (45 mins)"), (1, "08:30-09:15"))
        self.assertEqual(parse_period_and_time("P3-4 10:20-11:50 Hall 1"), (3, "10:20-11:50"))

        with self.assertRaises(ValueError) as ctx_en:
            parse_bell_periods_text("P99 08:30-09:15", lang="en")
        self.assertIn("out of range", str(ctx_en.exception))

        # Afternoon rollover after noon in build_bell_schedule_from_periods
        bell_roll = build_bell_schedule_from_periods({"1": "12:05-12:50", "2": "1:40-2:25"})
        self.assertEqual(bell_roll["regular"]["periods"]["2"], "13:40-14:25")
        self.assertEqual(bell_roll["regular"]["afternoon_start_period"], 2)

        # Block 10 line-0 is never eaten as a room override
        cleaned_blk, ov_blk = _extract_inline_room_overrides(
            "Block 10\nM1: R305",
            allow_space_override=True,
            elective_group_keys={"block10"},
        )
        self.assertEqual(cleaned_blk, "Block 10")
        self.assertEqual(ov_blk, {"M1": "R305"})

        # 2-col legend table distinguishes dual-teacher vs room-only
        leg = _parse_elective_legend_table(
            [
                ["Elective 1", "CHEM", "T05/T09"],
                ["Elective 1", "PHY", "P.LAB"],
            ]
        )
        self.assertEqual(leg["Elective 1"][0]["teacher"], "T05/T09")
        self.assertEqual(leg["Elective 1"][0]["room"], "")
        self.assertEqual(leg["Elective 1"][1]["room"], "P.LAB")

        # 10-col Odd/Even header row + first_day_col == 0
        oe_tbl = [
            ["Mon", "Tue", "Wed", "Thu", "Fri", "Mon", "Tue", "Wed", "Thu", "Fri"],
            ["CHIN", "ENG", "MATH", "CS", "PE", "ENG", "MATH", "CHIN", "CS", "VA"],
            ["MATH", "CHIN", "ENG", "PE", "CS", "MATH", "ENG", "CS", "CHIN", "MUS"],
        ]
        oe_res = parse_timetable_tables([oe_tbl])
        self.assertTrue(oe_res["ok"], oe_res.get("error"))
        self.assertEqual(oe_res["template"]["cycle_length"], 10)
        self.assertEqual(oe_res["template"]["grid"]["6"][0]["subject"], "ENG")
        self.assertEqual(oe_res["template"]["grid"]["10"][0]["subject"], "VA")

        # Per-subject #1/#2 counter & <=100 clamp
        long_subj = "S" * 110
        opts_ent = build_elective_option_entries(
            [
                {"subject": "CHEM", "teacher": "T1", "room": "C1"},
                {"subject": "PHY", "teacher": "T2", "room": "P1"},
                {"subject": "CHEM", "teacher": "T3", "room": "C2"},
                {"subject": "", "teacher": "T4", "room": "X1"},
                {"subject": long_subj, "teacher": None, "room": None},
                {"subject": long_subj, "teacher": "T5", "room": "R5"},
            ]
        )
        self.assertEqual([e["option_id"] for e in opts_ent[:3]], ["CHEM#1", "PHY", "CHEM#2"])
        self.assertTrue(all(len(e["option_id"]) <= 100 for e in opts_ent))
        self.assertTrue(opts_ent[-1]["option_id"].endswith("#2"))
        self.assertEqual(opts_ent[-2]["teacher"], "")

        # Strict AI JSON validation
        self.assertFalse(parse_ai_json_timetable('{"cycle_length":0,"grid":{"1":[{"period":1,"subject":"ENG"}]}}')["ok"])
        self.assertFalse(parse_ai_json_timetable('{"cycle_length":false,"grid":{"1":[{"period":1,"subject":"ENG"}]}}')["ok"])
        self.assertFalse(parse_ai_json_timetable('{"cycle_length":2,"grid":{"3":[{"period":1,"subject":"ENG"}]}}')["ok"])
        self.assertFalse(parse_ai_json_timetable('{"grid":{"1":[{"period":true,"subject":"ENG"}]}}')["ok"])
        self.assertFalse(parse_ai_json_timetable('{"grid":{"1":[{"period":1.5,"subject":"ENG"}]}}')["ok"])
        self.assertFalse(parse_ai_json_timetable('{"grid":{"1":[{"period":1,"subject":"   "}]}}')["ok"])
        self.assertFalse(parse_ai_json_timetable('{"grid":{"1":[{"period":1,"subject":"ENG"}],"Day 1":[{"period":1,"subject":"MATH"}]}}')["ok"])
        self.assertFalse(parse_ai_json_timetable('{"grid":{"1":[]}}')["ok"])
        ok_p = parse_ai_json_timetable(
            '{"grid":{"雙週三":[{"period":"P2","subject":"MATH"},{"subject":"ENG"}]}}'
        )
        self.assertTrue(ok_p["ok"], ok_p.get("error"))
        self.assertEqual([it["period"] for it in ok_p["template"]["grid"]["8"]], [2, 3])

    def test_wave9_parser_edge_cases(self) -> None:
        from timetable_parser import _parse_timetable_day_key, normalize_time_range, parse_period_and_time

        # 1. first_day_col == 0 table does not collapse all rows into Period 1
        col0_tbl = [
            ["Day 1", "Day 2", "Day 3"],
            ["ENG", "MATH", "CHIN"],
            ["MATH", "CHIN", "ENG"],
            ["CHIN", "ENG", "MATH"],
        ]
        r_col0 = parse_timetable_tables([col0_tbl])
        self.assertTrue(r_col0["ok"], r_col0.get("error"))
        self.assertEqual([x["period"] for x in r_col0["template"]["grid"]["1"]], [1, 2, 3])

        # 2. Form Period with time does not steal auto_p=1
        fp_tbl = [
            ["Time", "Day 1", "Day 2", "Day 3"],
            ["Form Period 08:10-08:30", "HM", "HM", "HM"],
            ["08:30-09:15", "ENG", "MATH", "CHIN"],
            ["09:15-10:00", "MATH", "CHIN", "ENG"],
        ]
        r_fp = parse_timetable_tables([fp_tbl])
        self.assertTrue(r_fp["ok"], r_fp.get("error"))
        self.assertEqual(r_fp["template"]["grid"]["1"][0]["subject"], "ENG")

        # 3. normalize_time_range handles PM propagation & Room 1.02
        self.assertEqual(normalize_time_range("下午1:40-2:25"), "13:40-14:25")
        self.assertEqual(normalize_time_range("1:40 PM - 2:25"), "13:40-14:25")
        self.assertEqual(normalize_time_range("7:00-7:45 PM"), "19:00-19:45")
        self.assertEqual(normalize_time_range("Room 1.02 08:30-09:15"), "08:30-09:15")

        # 4. Bare '15 min' is not misparsed as Period 15
        self.assertEqual(parse_period_and_time("15 min")[0], None)

        # 5. _parse_timetable_day_key handles A週/Odd/Even and rejects 'Week B Day 1'
        self.assertEqual(_parse_timetable_day_key("A週一"), 1)
        self.assertEqual(_parse_timetable_day_key("Even Tue"), 7)
        self.assertIsNone(_parse_timetable_day_key("Week B Day 1"))

        # 6. Non-list sections[].periods / non-dict compressed do not crash parse_ai_json_timetable
        bad_bell = parse_ai_json_timetable(
            '{"bell_schedule":{"regular":{"periods":{"1":"08:30-09:15"}},"compressed":"bad"},'
            '"grid":{"1":[{"period":1,"subject":"ENG"}]}}'
        )
        self.assertTrue(bad_bell["ok"], bad_bell.get("error"))
        self.assertIsInstance(bad_bell["template"]["bell_schedule"]["compressed"], dict)


if __name__ == "__main__":
    unittest.main()
