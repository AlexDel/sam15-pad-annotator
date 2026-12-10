import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class StaticClientTests(unittest.TestCase):
    def read_client(self):
        return (
            (ROOT / "web" / "index.html").read_text(),
            (ROOT / "web" / "app.js").read_text(),
            (ROOT / "web" / "styles.css").read_text(),
        )

    def test_required_accessible_controls_and_mobile_layout_exist(self):
        html, js, css = self.read_client()
        self.assertIn('id="consent"', html)
        self.assertIn('id="task"', html)
        self.assertIn("Какое состояние эта история вызвала лично у вас?", js)
        self.assertIn('name: "pl"', js)
        self.assertIn('name: "ar"', js)
        self.assertIn('name: "dm"', js)
        self.assertIn("@media", css)
        self.assertIn("/api/pages/", js)

    def test_consent_task_and_terminal_states_have_semantic_markup(self):
        html, _, _ = self.read_client()
        self.assertEqual(len(re.findall(r"<main\b", html)), 2)
        self.assertRegex(html, r'<main[^>]+id="consent"')
        self.assertRegex(html, r'<main[^>]+id="task"[^>]+hidden')
        self.assertRegex(html, r'<input[^>]+id="adult-consent"[^>]+type="checkbox"[^>]+required')
        self.assertIn('for="adult-consent"', html)
        self.assertIn("Мне есть 18 лет", html)
        self.assertIn('id="progress"', html)
        self.assertIn('max="8"', html)
        self.assertIn('id="progress-text"', html)
        self.assertIn('id="form-error"', html)
        self.assertIn('role="alert"', html)
        self.assertIn('aria-live="polite"', html)
        self.assertIn('id="final-state"', html)
        self.assertIn('id="retry"', html)
        self.assertIn("Правильных ответов нет", html)
        self.assertIn("лично у вас", html)

    def test_api_uses_only_task6_fields_and_same_origin_credentials(self):
        _, js, _ = self.read_client()
        self.assertIn('fetch(path, {credentials: "same-origin"', js)
        self.assertIn('headers: {"Content-Type": "application/json"}', js)
        self.assertIn('api("/api/session")', js)
        self.assertIn('api("/api/session", {method: "POST"', js)
        self.assertIn("JSON.stringify({consent: true})", js)
        self.assertNotIn('campaign: "pilot"', js)
        self.assertNotIn("CAMPAIGN", js)
        self.assertIn('api("/api/pages", {method: "POST"', js)
        self.assertIn("encodeURIComponent(page.page_id)", js)
        self.assertIn("result.pages_submitted", js)
        self.assertIn("result.finished", js)
        self.assertIn("result.duplicate", js)
        for private_field in ("quality", "golden", "recent_misses", "item.kind"):
            self.assertNotIn(private_field, js)

    def test_scale_labels_svg_geometry_and_nine_positions_match_sam_template(self):
        _, js, _ = self.read_client()
        for scale in (
            'name: "pl", title: "Удовольствие", lo: "1 — крайне неприятно", hi: "9 — крайне приятно"',
            'name: "ar", title: "Возбуждение", lo: "1 — полное спокойствие", hi: "9 — сильнейшее возбуждение"',
            'name: "dm", title: "Доминирование", lo: "1 — беспомощность", hi: "9 — полный контроль"',
        ):
            self.assertIn(scale, js)
        self.assertIn("for (let value = 1; value <= 9; value += 1)", js)
        self.assertIn("[0, 0.25, 0.5, 0.75, 1]", js)
        self.assertIn("0.55 + 0.5 * t", js)
        self.assertIn('transform="translate(50 58) scale(', js)
        self.assertIn('<circle cx="50" cy="26" r="17"/>', js)
        self.assertIn('<rect x="31" y="47" width="38" height="44" rx="9"/>', js)
        self.assertIn("(t - 0.5) * 22", js)
        self.assertIn("1.2 + 2.6 * t", js)
        self.assertIn("[0, 0, 1, 2, 2][Math.round(t * 4)]", js)
        self.assertIn("3 + 11 * t", js)

    def test_svg_formatting_preserves_python_ties_to_even_rounding(self):
        _, js, _ = self.read_client()
        self.assertIn("function pythonFixed(value, digits)", js)
        manikin_source = js.split("function manikin(scale, t)", 1)[1].split("function positionLabel", 1)[0]
        self.assertNotIn(".toFixed(", manikin_source)

    def test_terminal_retry_does_not_restore_an_expired_page(self):
        _, js, _ = self.read_client()
        show_terminal = js.split("function showTerminal(kind)", 1)[1].split("function handleError", 1)[0]
        self.assertIn('if (kind === "expired" || kind === "error")', show_terminal)
        self.assertIn("await loadNextPage();", show_terminal)

    def test_draft_recovery_and_exact_fifteen_value_validation_are_present(self):
        _, js, _ = self.read_client()
        self.assertIn('const DRAFT_KEY = "sam15-draft-v1"', js)
        self.assertIn("sessionStorage.setItem(DRAFT_KEY", js)
        self.assertIn("sessionStorage.getItem(DRAFT_KEY)", js)
        self.assertIn("sessionStorage.removeItem(DRAFT_KEY)", js)
        self.assertIn("function selectedRatings(items)", js)
        self.assertIn("function saveDraft()", js)
        self.assertIn("function restoreDraft()", js)
        self.assertIn('addEventListener("change", saveDraft)', js)
        self.assertIn("ratings.length !== 15", js)
        self.assertIn("!Number.isInteger(v) || v < 1 || v > 9", js)
        self.assertIn("Заполните все три шкалы для каждого текста", js)

    def test_finished_blocked_expired_and_network_errors_are_handled(self):
        _, js, _ = self.read_client()
        for state in ("finished", "blocked", "expired", "network"):
            self.assertRegex(js, rf'{state}:\s*\{{')
        self.assertIn('session.status === "blocked"', js)
        self.assertIn('session.status === "finished"', js)
        self.assertIn("error.status === 410", js)
        self.assertIn('showTerminal("network")', js)

    def test_client_has_no_token_storage_frameworks_or_embedded_story_bank(self):
        html, js, _ = self.read_client()
        self.assertNotIn("localStorage", js)
        self.assertNotRegex(js, r"(?i)(session.?token|participant.?token|raw.?token)")
        self.assertNotIn("console.log", js)
        self.assertNotIn("innerHTML = item.text", js)
        self.assertIn("story.textContent = item.text", js)
        self.assertNotRegex(html, r"<script[^>]+src=[\"']https?://")
        self.assertNotRegex(html, r"<link[^>]+href=[\"']https?://")
        self.assertNotRegex(js, r"(?i)(import\s|require\(|react|vue|angular)")

    def test_early_finish_shows_exhausted_texts_instead_of_page_cap(self):
        _, js, _ = self.read_client()
        show_terminal = js.split("function showTerminal(kind)", 1)[1].split("function handleError", 1)[0]
        self.assertIn('kind === "finished" && pagesSubmitted < TOTAL_PAGES', show_terminal)
        self.assertIn("все тексты пройдены", show_terminal)
        self.assertIn("Вы оценили все доступные тексты", show_terminal)

    def test_responsive_controls_have_touch_targets_and_visible_focus(self):
        _, _, css = self.read_client()
        self.assertIn("repeat(9", css)
        self.assertIn("overflow-x: auto", css)
        self.assertIn("min-height: 44px", css)
        self.assertIn(":focus-visible", css)
        self.assertIn("@media (max-width: 600px)", css)
        self.assertIn("[hidden]", css)


if __name__ == "__main__":
    unittest.main()
