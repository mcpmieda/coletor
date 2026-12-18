from __future__ import annotations

from collections import Counter
from dataclasses import asdict, replace
from pathlib import Path
import importlib.util
import json
import re
import sys
import unittest
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
spec = importlib.util.spec_from_file_location("generate_fixture", ROOT / "scripts" / "generate_fixture.py")
fixture_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture_module)
build_fixture = fixture_module.build_fixture

from coletor.models import MappingValidation, plain
from coletor.parser import _TreeReader, _feed_serialized, _read_tree, parse_annual_html
from coletor.validation import build_safe_payload, canonical_snapshot_id, validate_for_transmission


def shape(node):
    """A tree as nested tuples; neighbouring text chunks as one (their split never matters)."""
    children, text = [], []
    for child in node.children:
        if isinstance(child, str):
            text.append(child)
            continue
        if text: children.append(''.join(text)); text = []
        children.append(shape(child))
    if text: children.append(''.join(text))
    return (node.tag, tuple(sorted(node.attrs.items())), tuple(children))


def slow_tree(html):
    tree = _TreeReader()
    tree.feed(html)
    tree.close()
    return tree


def captured(html):
    """The fixture as the worker captures a diary: only the report, written by the browser itself."""
    start, end = html.index('<div class="container-fluid"'), html.rindex('</div>') + len('</div>')
    return '<html><body>' + html[start:end] + '</body></html>'


class SerializedReaderTests(unittest.TestCase):
    """The fast reading of a browser-written diary gives exactly what html.parser gives."""

    def same(self, html):
        fast = _TreeReader()
        self.assertTrue(_feed_serialized(fast, html), html[:80])
        slow = slow_tree(html)
        self.assertEqual(shape(fast.root), shape(slow.root))
        self.assertEqual((fast.malformed, fast.closed_tags, fast.node_count, [n.tag for n in fast.stack]),
                         (slow.malformed, slow.closed_tags, slow.node_count, [n.tag for n in slow.stack]))

    def test_a_captured_diary_reads_the_same_either_way(self):
        for edge in (False, True):
            html = captured(build_fixture(include_edge_cases=edge))
            self.same(html)
            fast = parse_annual_html(html, "TESTE-A", 2026)
            # The same diary with a comment the fast reading leaves alone goes through html.parser:
            # the result is the same.
            other = html.replace('<body>', '<body><!-- a -- b -->', 1)
            self.assertFalse(_feed_serialized(_TreeReader(), other))
            self.assertEqual(asdict(fast), asdict(parse_annual_html(other, "TESTE-A", 2026)))
            self.assertEqual(len(fast.students), 3)

    def test_entities_attributes_void_and_unbalanced_tags(self):
        for html in ('<html><body><div class="a b" colspan="2">D&apos;AVILA &amp; C&#233;u&nbsp;x &lt;b&gt;</div></body></html>',
                     '<HTML><BODY><DIV CLASS="x">a<BR>b<hr></DIV></BODY></HTML>',
                     '<html><body><p title="a b">x</p> \n </body></html>\n',
                     '<html><body><div><span>sem fechar</div></body></html>',
                     '<html><body></p><div></div></span></body></html>',
                     '<html><body><div class="">&notanentity; &amp</div></body>',
                     '<html><body><div>antes<!-- comentário\n de <b>duas</b> linhas -->depois</div><!----></body></html>',
                     'texto solto &amp; nada mais'):
            self.same(html)

    def test_anything_else_is_left_to_html_parser(self):
        # An entity in an attribute: html.parser keeps "&ltx" as written there (the text rule gives "<x").
        for html in ('<html><body><p title="a &amp; &quot;b&quot;">x</p></body></html>', '<html><body><b title="&ltx">x</b></body></html>',
                     '<!doctype html><html><body></body></html>', '<html><body><!-- a -- b --></body></html>',
                     '<html><body><!--> x --></body></html>', '<html><body><!---> x --></body></html>',
                     '<html><body><!-- sem fim </body></html>', '<html><body><!-- a --!></body></html>',
                     '<html><body><script>if (a < b) {}</script></body></html>', '<html><body><style>p{}</style></body></html>',
                     '<html><head><title>a</title></head><body></body></html>', "<html><body><div class='x'></div></body></html>",
                     '<html><body><div class=x></div></body></html>', '<html><body><input disabled></body></html>',
                     '<html><body><br/></body></html>', '<html><body>1 < 2</body></html>', '<html><body><div  class="x"></div></body></html>',
                     '<html><body><div class="a>b"></div></body></html>', '<html><body></div class="x"></body></html>',
                     '<html><body><textarea><b></textarea></body></html>', '<html><body><?php ?></body></html>'):
            self.assertFalse(_feed_serialized(_TreeReader(), html), html)
            self.assertEqual(shape(_read_tree(html).root), shape(slow_tree(html).root))

    def test_the_limits_hold_in_the_fast_reading_too(self):
        with self.assertRaises(ValueError):
            _feed_serialized(_TreeReader(), '<html><body>' + '<div>' * 300 + '</div>' * 300 + '</body></html>')
        snapshot = parse_annual_html('<html><body>' + '<div>' * 300 + '</div>' * 300 + '</body></html>', "TESTE-A", 2026)
        self.assertEqual([issue.code for issue in snapshot.issues], ["DOCUMENT_MALFORMED"])


class AnnualParserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.clean_html = build_fixture(include_edge_cases=False)
        cls.clean = parse_annual_html(cls.clean_html, "TESTE-A", 2026)
        cls.edge_html = build_fixture()
        cls.edge = parse_annual_html(cls.edge_html, "TESTE-A", 2026)

    def codes(self, snapshot):
        return {issue.code for issue in snapshot.issues}

    def test_plain_is_asdict(self):
        for value in (self.clean, self.edge, validate_for_transmission(self.edge)):
            self.assertEqual(plain(value), asdict(value))
            self.assertEqual(list(plain(value)), list(asdict(value)))  # Same key order: same snapshot id.

    def mapping(self, snapshot=None):
        snapshot = snapshot or self.clean
        return MappingValidation(snapshot.snapshot_id, snapshot.class_id, snapshot.year,
                                 {s.source_student_ref: f"api-test-uid-{i}" for i, s in enumerate(snapshot.students)},
                                 validated_by_api=True, api_validation_id="fake-receipt-unit-test-only")

    def test_fixture_is_explicitly_synthetic_and_matches_generator(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "synthetic.html"
            target.write_text(build_fixture(), encoding="utf-8")
            self.assertEqual(target.read_text(encoding="utf-8"), self.edge_html)
        self.assertEqual([s.display_name for s in self.edge.students],
                         ["Aluno sintético 001", "Aluno sintético 002", "Aluno sintético 003"])
        self.assertIn("synthetic", self.edge.source_format)

    def test_every_valid_calendar_day_has_six_distinct_slots(self):
        self.assertTrue(self.clean.source_document_complete)
        self.assertEqual(len(self.clean.records), 3 * (365 - 31) * 6)
        self.assertEqual(Counter(r.lesson for r in self.clean.records), {i: 3 * 334 for i in range(1, 7)})
        self.assertFalse(any(r.date == "2026-02-29" for r in self.clean.records))
        self.assertFalse(any(r.date == "2026-04-31" for r in self.clean.records))

    def test_leap_year_has_february_29(self):
        leap = parse_annual_html(build_fixture(year=2024, include_edge_cases=False), "TESTE-A", 2024)
        self.assertEqual(len(leap.records), 3 * (366 - 31) * 6)
        self.assertEqual(sum(r.date == "2024-02-29" for r in leap.records), 18)
        self.assertTrue(leap.source_document_complete)

    def test_ambiguous_tokens_never_become_present(self):
        records = [r for r in self.edge.records if r.source_symbol == "•"]
        self.assertEqual(len(records), 1)
        self.assertTrue(all(r.state == "planned_unknown" for r in records))
        result = validate_for_transmission(self.edge, self.mapping(self.edge))
        self.assertFalse(result.allowed)
        self.assertIn("ATTENDANCE_UNRESOLVED", {i.code for i in result.issues})

    def test_unknown_code_is_preserved_but_blocks(self):
        unknown = [r for r in self.edge.records if r.source_symbol == "?"]
        self.assertEqual(len(unknown), 1)
        self.assertEqual(unknown[0].state, "unknown")
        self.assertIn("SOURCE_SYMBOL_UNKNOWN", self.codes(self.edge))

    def test_marked_invalid_date_is_not_a_record(self):
        self.assertIn("INVALID_DATE_MARKED", self.codes(self.edge))
        self.assertFalse(any(r.date.endswith("02-31") for r in self.edge.records))
        self.assertFalse(validate_for_transmission(self.edge, self.mapping(self.edge)).allowed)

    def test_blank_is_neither_present_nor_absent(self):
        blanks = [r for r in self.clean.records if r.source_symbol == ""]
        self.assertTrue(blanks)
        self.assertTrue(all(r.state == "unmarked" for r in blanks))

    def test_no_mat_no_durable_identity(self):
        self.assertTrue(all(s.mat is None for s in self.clean.students))
        self.assertFalse(self.clean.source_student_refs_durable)
        serialized = json.dumps(asdict(self.clean), ensure_ascii=False)
        self.assertNotIn("studentUid", serialized)
        self.assertEqual([s.source_student_ref for s in self.clean.students], ["row:1", "row:2", "row:3"])

    def test_determinism_and_json_serialization(self):
        second = parse_annual_html(self.clean_html, "TESTE-A", 2026)
        self.assertEqual(asdict(self.clean), asdict(second))
        self.assertEqual(json.loads(json.dumps(asdict(self.clean)))["snapshot_id"], self.clean.snapshot_id)
        self.assertEqual(self.clean.snapshot_id, canonical_snapshot_id(self.clean))

    def test_login_and_empty_document_are_blocked(self):
        login = parse_annual_html('<html><body><form><input type="password"></form></body></html>', "TESTE-A", 2026)
        self.assertIn("LOGIN_PAGE", self.codes(login))
        self.assertFalse(login.source_document_complete)
        self.assertIn("DOCUMENT_EMPTY", self.codes(parse_annual_html("", "TESTE-A", 2026)))

    def test_arbitrary_html_is_not_guessed(self):
        snapshot = parse_annual_html('<html><body><h1>Diário 2026</h1><p>Aluno sintético 001 P</p></body></html>', "TESTE-A", 2026)
        self.assertEqual(snapshot.records, [])
        self.assertIn("REPORT_STRUCTURE_UNSUPPORTED", self.codes(snapshot))

    def test_scope_mismatch_is_blocked(self):
        self.assertIn("CLASS_MISMATCH", self.codes(parse_annual_html(self.clean_html, "OUTRA", 2026)))
        self.assertIn("YEAR_MISMATCH", self.codes(parse_annual_html(self.clean_html, "TESTE-A", 2025)))

    def test_truncated_and_malformed_document_are_blocked(self):
        truncated = parse_annual_html(self.clean_html[:-100], "TESTE-A", 2026)
        self.assertFalse(truncated.source_document_complete)
        self.assertIn("DOCUMENT_MALFORMED", self.codes(truncated))
        malformed = parse_annual_html(self.clean_html.replace('</tbody>', '</wrong>', 1), "TESTE-A", 2026)
        self.assertIn("DOCUMENT_MALFORMED", self.codes(malformed))

    def test_missing_card_month_and_cell_are_detected(self):
        fewer = parse_annual_html(self.clean_html.replace('data-student-count="3"', 'data-student-count="4"'), "TESTE-A", 2026)
        self.assertIn("ROSTER_INCOMPLETE", self.codes(fewer))
        month = parse_annual_html(self.clean_html.replace('<td>FEV/2026</td>', '<td>JAN/2026</td>', 1), "TESTE-A", 2026)
        self.assertIn("MONTH_COVERAGE_INVALID", self.codes(month))
        cell = parse_annual_html(self.clean_html.replace(f'<div style="{fixture_module.SLOT_STYLE}" data-day="1" data-lesson="1"></div>', '', 1), "TESTE-A", 2026)
        self.assertIn("GRID_COVERAGE_INVALID", self.codes(cell))

    def test_duplicate_rows_and_slots_are_rejected(self):
        duplicate_row = parse_annual_html(self.clean_html.replace('data-student-row="2"', 'data-student-row="1"'), "TESTE-A", 2026)
        self.assertIn("DUPLICATE_STUDENT_ROW", self.codes(duplicate_row))
        cell = f'<div style="{fixture_module.SLOT_STYLE}" data-day="1" data-lesson="1"></div>'
        duplicate_cell = parse_annual_html(self.clean_html.replace(cell, cell + cell, 1), "TESTE-A", 2026)
        self.assertIn("GRID_COVERAGE_INVALID", self.codes(duplicate_cell))

    def test_absent_api_receipt_blocks_and_names_are_not_in_errors(self):
        result = validate_for_transmission(self.clean)
        self.assertFalse(result.allowed)
        self.assertIn("API_MAPPING_REQUIRED", {i.code for i in result.issues})
        with self.assertRaises(ValueError) as caught:
            build_safe_payload(self.clean, None)
        self.assertNotIn("Aluno", str(caught.exception))
        self.assertTrue(all("Aluno" not in i.message for i in self.edge.issues + result.issues))

    def test_mapping_is_bound_to_exact_snapshot_scope_and_roster(self):
        for mapping, expected in (
            (replace(self.mapping(), snapshot_id="another"), "API_MAPPING_SCOPE_MISMATCH"),
            (replace(self.mapping(), class_id="another"), "API_MAPPING_SCOPE_MISMATCH"),
            (replace(self.mapping(), year=2025), "API_MAPPING_SCOPE_MISMATCH"),
            (replace(self.mapping(), source_to_student_uid={}), "API_MAPPING_INCOMPLETE"),
            (replace(self.mapping(), source_to_student_uid={s.source_student_ref: "same" for s in self.clean.students}), "API_MAPPING_DUPLICATE_UID"),
            (replace(self.mapping(), validated_by_api=False), "API_MAPPING_REQUIRED"),
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, {i.code for i in validate_for_transmission(self.clean, mapping).issues})

    def test_edited_snapshot_and_duplicate_record_are_rejected(self):
        changed = replace(self.clean, records=self.clean.records[1:])
        self.assertIn("SNAPSHOT_CHANGED", {i.code for i in validate_for_transmission(changed, self.mapping()).issues})
        duplicate = replace(self.clean, records=self.clean.records + self.clean.records[:1])
        self.assertIn("DUPLICATE_RECORD", {i.code for i in validate_for_transmission(duplicate, self.mapping()).issues})

    def test_synthetic_payload_is_forbidden_even_with_complete_mapping(self):
        mapping = self.mapping()
        with self.assertRaisesRegex(ValueError, "SYNTHETIC_TRANSMISSION_FORBIDDEN"):
            build_safe_payload(self.clean, mapping)

    def test_forged_source_label_and_receipt_cannot_authorize_prototype(self):
        forged = replace(self.clean, source_format="smecel-annual-v1")
        forged = replace(forged, snapshot_id=canonical_snapshot_id(forged))
        result = validate_for_transmission(forged, self.mapping(forged))
        self.assertFalse(result.allowed)
        self.assertIn("SOURCE_PROVENANCE_REQUIRED", {i.code for i in result.issues})
        mapping = self.mapping(forged)
        with self.assertRaisesRegex(ValueError, "TRANSMISSION_DISABLED"):
            build_safe_payload(forged, mapping)

    def test_real_shape_is_previewed_but_provenance_remains_blocked(self):
        raw = re.sub(r' data-(?:report|class-id|year|student-count|student-row|report-end)="[^"]*"', '', self.clean_html)
        snapshot = parse_annual_html(raw, "13331", 2026)
        self.assertEqual(snapshot.source_format, "smecel-annual-v1")
        self.assertEqual(len(snapshot.students), 3)
        self.assertIn("CLASS_ID_UNVERIFIED", self.codes(snapshot))
        self.assertIn("ROSTER_COMPLETENESS_UNVERIFIED", self.codes(snapshot))
        self.assertFalse(snapshot.source_document_complete)
        self.assertFalse(validate_for_transmission(snapshot, self.mapping(snapshot)).allowed)

    def test_icon_states_are_preserved_without_inventing_presence(self):
        records = {r.lesson: r for r in self.edge.records if r.source_student_ref == "row:1" and r.date == "2026-02-02"}
        self.assertEqual(records[1].state, "absent")
        self.assertEqual(records[2].state, "excused_absent")
        self.assertEqual(records[3].state, "planned_unknown")
        self.assertEqual(records[4].state, "non_school_day")
        self.assertEqual(records[5].state, "outside_enrollment")
        self.assertEqual(records[6].state, "unknown")
        self.assertEqual(records[2].source_symbol, "icon:ls-color-warning.ls-ico-info")
        self.assertFalse(any(r.state == "present" for r in self.edge.records))

    def test_symbol_shape_class_and_legend_must_agree(self):
        for html in (
            self.clean_html.replace('class="ls-color-danger"', 'class="ls-color-warning"', 1),
            self.clean_html.replace('falta não justificada', 'significado não confirmado'),
            self.clean_html.replace('<strong><span class="ls-color-danger">X</span></strong>', 'X', 1),
        ):
            snapshot = parse_annual_html(html, "TESTE-A", 2026)
            self.assertIn("SOURCE_SYMBOL_UNKNOWN", self.codes(snapshot))
        missing_legend = re.sub(r'<p style="margin:8px 0 0 0;">.*?</p>', '', self.clean_html)
        self.assertIn("LEGEND_UNVERIFIED", self.codes(parse_annual_html(missing_legend, "TESTE-A", 2026)))

    def blue_x(self, legend_entry):
        """The clean fixture with its first red X turned into Smecel's blue X and a legend entry."""
        red = '<strong><span class="ls-color-danger">X</span></strong>'
        html = self.clean_html.replace(red, '<strong><span class="ls-color-info">X</span></strong>', 1)
        if legend_entry:
            html = html.replace('X = falta não justificada; ', 'X = falta não justificada; ' + legend_entry, 1)
        first = next(r for r in self.clean.records if r.state == "absent")
        snapshot = parse_annual_html(html, "TESTE-A", 2026)
        return snapshot, next(r for r in snapshot.records
                              if (r.source_student_ref, r.date, r.lesson) == (first.source_student_ref, first.date, first.lesson))

    def test_blue_x_is_a_justified_absence_whatever_smecel_says_about_excusing_it(self):
        # Owner decision 20/10/2026: the blue X ("falta com motivo informado") counts like the yellow
        # icon. Smecel's "(não abona)" today, or an "(abona)" tomorrow, must not change it.
        for entry in ('<span class="ls-color-info"><strong>X</strong></span> = falta com motivo informado (não abona); ',
                      '<span class="ls-color-info"><strong>X</strong></span> = falta com motivo informado (abona); ',
                      '<span class="ls-color-info"><strong>X</strong></span> = falta com motivo informado; '):
            snapshot, record = self.blue_x(entry)
            self.assertEqual(record.state, "excused_absent")
            self.assertEqual(record.source_symbol, "X:ls-color-info")
            self.assertNotIn("SOURCE_SYMBOL_UNKNOWN", self.codes(snapshot))
            self.assertEqual(Counter(r.state for r in snapshot.records)["absent"],
                             Counter(r.state for r in self.clean.records)["absent"] - 1)

    def test_blue_x_without_its_legend_is_not_guessed(self):
        snapshot, record = self.blue_x(None)
        self.assertEqual(record.state, "unknown")
        self.assertIn("SOURCE_SYMBOL_UNKNOWN", self.codes(snapshot))

    def fp(self, legend_entry):
        """The clean fixture with its first red X turned into Smecel's FP (18/11/2026) and a legend entry."""
        red = '<strong><span class="ls-color-danger">X</span></strong>'
        html = self.clean_html.replace(red, '<strong><span class="ls-color-warning freq-grade-fp">FP</span></strong>', 1)
        if legend_entry:
            html = html.replace('X = falta não justificada; ', 'X = falta não justificada; ' + legend_entry, 1)
        first = next(r for r in self.clean.records if r.state == "absent")
        snapshot = parse_annual_html(html, "TESTE-A", 2026)
        return snapshot, next(r for r in snapshot.records
                              if (r.source_student_ref, r.date, r.lesson) == (first.source_student_ref, first.date, first.lesson))

    def test_fp_is_a_lesson_still_to_be_marked(self):
        snapshot, record = self.fp('<strong class="ls-color-warning">FP</strong> frequência pendente; ')
        self.assertEqual((record.state, record.source_symbol), ("pending", "FP"))
        self.assertNotIn("SOURCE_SYMBOL_UNKNOWN", self.codes(snapshot))
        self.assertFalse(any(r.state == "present" for r in snapshot.records))

    def test_fp_without_its_legend_is_not_guessed(self):
        snapshot, record = self.fp(None)
        self.assertEqual(record.state, "unknown")
        self.assertIn("SOURCE_SYMBOL_UNKNOWN", self.codes(snapshot))

    def test_calendar_icon_is_a_non_school_day_only_with_its_legend(self):
        records = {r.lesson: r for r in self.edge.records if r.source_student_ref == "row:1" and r.date == "2026-02-02"}
        self.assertEqual(records[4].state, "non_school_day")
        self.assertEqual(records[4].source_symbol, "icon:ls-ico-calendar")
        # Without "dia não letivo" in the legend the icon is not trusted as a day off.
        edge = parse_annual_html(self.edge_html.replace("dia não letivo", "evento"), "TESTE-A", 2026)
        changed = next(r for r in edge.records if r.source_student_ref == "row:1" and r.date == "2026-02-02" and r.lesson == 4)
        self.assertEqual(changed.state, "unknown")

    def test_empty_month_cell_and_nbsp_stay_unmarked(self):
        empty_cell = '<td>\n' + ''.join(f'<div style="{fixture_module.SLOT_STYLE}" data-day="1" data-lesson="{i}"></div>\n' for i in range(1, 7)) + '</td>'
        html = self.clean_html.replace(empty_cell, '<td></td>', 1)
        self.assertNotEqual(html, self.clean_html)
        snapshot = parse_annual_html(html, "TESTE-A", 2026)
        self.assertEqual(snapshot.records, self.clean.records)
        nbsp = parse_annual_html(self.clean_html.replace('data-day="1" data-lesson="1"></div>', 'data-day="1" data-lesson="1">&nbsp;</div>', 1), "TESTE-A", 2026)
        self.assertEqual(nbsp.records, self.clean.records)

    def test_sensitive_header_fields_are_not_retained(self):
        snapshot = parse_annual_html(self.clean_html.replace('[não coletado]', 'private-header-canary'), "TESTE-A", 2026)
        self.assertNotIn('private-header-canary', json.dumps(asdict(snapshot)))

    def test_lesson_order_is_verified_independent_of_css_width(self):
        changed = self.clean_html.replace('<div>1</div><div>2</div>', '<div>2</div><div>1</div>', 1)
        self.assertIn("LESSON_HEADER_INVALID", self.codes(parse_annual_html(changed, "TESTE-A", 2026)))
        css = self.clean_html.replace('width:16.666666666667%', 'width:17%')
        self.assertEqual(parse_annual_html(css, "TESTE-A", 2026).records, self.clean.records)


class StudentHeaderByLabelTests(unittest.TestCase):
    """Since 10/2026 some Smecel cards append a value after Data da matrícula."""
    END = "Data da matrícula: <strong>[não coletado]</strong>"

    def parse(self, html):
        snapshot = parse_annual_html(html, "TESTE-A", 2026)
        return snapshot, Counter(i.code for i in snapshot.issues if i.severity == "error")

    def test_trailing_extra_value_keeps_the_student(self):
        html = build_fixture(include_edge_cases=False).replace(
            self.END, self.END + "<br><strong>SITUAÇÃO SINTÉTICA</strong>", 2)
        snapshot, errors = self.parse(html)
        self.assertNotIn("STUDENT_HEADER_INVALID", errors)
        self.assertNotIn("STUDENT_NAME_MISSING", errors)
        self.assertEqual(snapshot.students[0].display_name, "Aluno sintético 001")
        self.assertEqual(snapshot.students[1].display_name, "Aluno sintético 002")

    def test_missing_reordered_or_repeated_labels_fail_closed(self):
        base = build_fixture(include_edge_cases=False)
        for html in (base.replace("Nascimento: <strong>[não coletado]</strong><br>", "", 1),
                     base.replace("Turma:", "Classe:", 1),
                     base.replace(self.END, self.END + "<br>Turma: <strong>X</strong>", 1),
                     base.replace(self.END, self.END + "".join("<strong>x</strong>" for _ in range(4)), 1)):
            _, errors = self.parse(html)
            self.assertIn("STUDENT_HEADER_INVALID", errors)


if __name__ == "__main__":
    unittest.main()
