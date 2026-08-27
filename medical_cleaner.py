import re
import sys
import json
import argparse
import pyperclip
from pathlib import Path
from tqdm import tqdm
from thefuzz import fuzz
from presidio_analyzer import AnalyzerEngine
from presidio_analyzer.nlp_engine import SpacyNlpEngine
from presidio_anonymizer import AnonymizerEngine
from presidio_anonymizer.entities import OperatorConfig

_SCRIPT_DIR = Path(__file__).resolve().parent

_REQUIRED_CONFIG_KEYS = (
    "emr_line_metadata",
    "boilerplate",
    "epic_phi_patterns",
    "literal_replacements",
    "clinical_headers",
)


def _compile_or_exit(pattern: str, flags: int, context: str):
    try:
        return re.compile(pattern, flags=flags)
    except re.error as e:
        print(f"Invalid regular expression ({context}): {e}")
        sys.exit(1)


class MedicalCleaner:
    def __init__(self, config_path=None, wrap_output: bool = True):
        self.wrap_output = wrap_output
        path = (_SCRIPT_DIR / "config.json") if config_path is None else Path(config_path)

        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = f.read()
        except FileNotFoundError:
            print(f"Error: {path} not found. Place config.json next to medical_cleaner.py or pass a path.")
            sys.exit(1)

        try:
            self.config = json.loads(raw)
        except json.JSONDecodeError as e:
            print(f"Invalid JSON in {path}: {e}")
            sys.exit(1)

        missing = [k for k in _REQUIRED_CONFIG_KEYS if k not in self.config]
        if missing:
            print(f"config.json missing required key(s): {', '.join(missing)}")
            sys.exit(1)

        cfg = self.config
        self.emr_meta_regex = [
            _compile_or_exit(p, re.IGNORECASE | re.MULTILINE, f"emr_line_metadata[{i}]")
            for i, p in enumerate(cfg["emr_line_metadata"])
        ]
        self.boiler_regex = [
            _compile_or_exit(p, re.IGNORECASE | re.DOTALL | re.MULTILINE, f"boilerplate[{i}]")
            for i, p in enumerate(cfg["boilerplate"])
        ]
        self.phi_regex = []
        for i, pair in enumerate(cfg["epic_phi_patterns"]):
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                print(f"epic_phi_patterns[{i}] must be a two-element [pattern, replacement] list.")
                sys.exit(1)
            r = _compile_or_exit(pair[0], re.IGNORECASE, f"epic_phi_patterns[{i}]")
            self.phi_regex.append((r, pair[1]))
        self.literal_regex = []
        for i, pair in enumerate(cfg["literal_replacements"]):
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                print(f"literal_replacements[{i}] must be a two-element [pattern, replacement] list.")
                sys.exit(1)
            r = _compile_or_exit(pair[0], re.IGNORECASE, f"literal_replacements[{i}]")
            self.literal_regex.append((r, pair[1]))
        self.header_regex = []
        for i, h in enumerate(cfg["clinical_headers"]):
            pat = rf"^\s*({h})\s*:?\s*$"
            self.header_regex.append(
                _compile_or_exit(pat, re.IGNORECASE | re.MULTILINE, f"clinical_headers[{i}] ({h!r})")
            )

        self._dup_note_cfg = self.config.get("duplicate_note_detection") or {}
        self._dup_note_splitter = None
        if self._dup_note_cfg.get("enabled") is not False:
            sp = self._dup_note_cfg.get(
                "split_pattern",
                r"(?=^(?:Progress Notes by .+|Attestation signed by .+)$)",
            )
            self._dup_note_splitter = _compile_or_exit(
                sp, re.MULTILINE | re.IGNORECASE, "duplicate_note_detection.split_pattern"
            )

        nlp_engine = SpacyNlpEngine(
            models=[{"lang_code": "en", "model_name": "en_core_web_sm"}]
        )
        self.analyzer = AnalyzerEngine(nlp_engine=nlp_engine)
        self.anonymizer = AnonymizerEngine()
        self.allow_list = set(term.lower() for term in self.config.get("nlp_allow_list", []))
        self.nlp_low_confidence_threshold = float(self.config.get("nlp_low_confidence_threshold", 0.6))

        # Optional local embedding model for semantic (meaning-based) near-duplicate detection.
        # Off by default; requires `pip install -r requirements-ai.txt`. Falls back to fuzzy
        # string matching alone if disabled or unavailable — see _get_embedder().
        self._semantic_cfg = self.config.get("semantic_dedup") or {}
        self._embedder = None
        self._embedder_failed = False

        # Populated by clean(): counts only (no PHI/patient text) describing what was
        # removed or redacted on the most recent call. Useful for an audit trail.
        self.last_report: dict = {}

    def _body_after_first_line(self, segment: str) -> str:
        s = segment.strip()
        if not s or "\n" not in s:
            return ""
        return s.split("\n", 1)[1].strip()

    def _apply_duplicate_note_dedup(self, text: str) -> tuple[str, int]:
        """Drop near-duplicate Epic note blocks (e.g. same progress note pasted twice) by body text."""
        if self._dup_note_splitter is None:
            return text, 0
        cfg = self._dup_note_cfg
        min_body = int(cfg.get("min_body_chars", 400))
        threshold = int(cfg.get("similarity_threshold", 90))
        parts = self._dup_note_splitter.split(text)
        if len(parts) <= 1:
            return text, 0

        kept: list[str] = [parts[0]]
        seen_bodies: list[str] = []
        dropped = 0

        for seg in parts[1:]:
            body = self._body_after_first_line(seg)
            if len(body) < min_body:
                kept.append(seg)
                continue
            b_low = body.lower()
            if any(fuzz.ratio(b_low, p.lower()) >= threshold for p in seen_bodies):
                dropped += 1
                continue
            seen_bodies.append(body)
            kept.append(seg)

        return "".join(kept), dropped

    def _get_embedder(self):
        """Lazily loads the local embedding model for semantic dedup, if enabled and available.

        Returns None (and falls back to fuzzy-only matching) when semantic_dedup is disabled,
        the optional `fastembed` package isn't installed, or the model fails to load. Failures
        are only warned about once per cleaner instance.
        """
        if not self._semantic_cfg.get("enabled") or self._embedder_failed:
            return None
        if self._embedder is not None:
            return self._embedder

        try:
            from fastembed import TextEmbedding
        except ImportError:
            print(
                "Warning: semantic_dedup.enabled is true but the optional 'fastembed' package "
                "isn't installed (pip install -r requirements-ai.txt). Falling back to fuzzy-only "
                "deduplication.",
                file=sys.stderr,
            )
            self._embedder_failed = True
            return None

        model_name = self._semantic_cfg.get("model_name", "BAAI/bge-small-en-v1.5")
        try:
            self._embedder = TextEmbedding(model_name=model_name)
        except Exception as e:
            print(
                f"Warning: failed to load semantic dedup model '{model_name}': {e}. "
                "Falling back to fuzzy-only deduplication.",
                file=sys.stderr,
            )
            self._embedder_failed = True
            return None

        return self._embedder

    def _apply_fuzzy_deduplication(self, text: str, threshold: int = 95) -> tuple[str, int]:
        """Removes note bloat by matching paragraphs that are near-duplicates (copy-forwarded).

        Uses local sentence embeddings (config: semantic_dedup.enabled) when available, so a
        copy-forwarded note with updated vitals/dates is still caught even though the raw text
        differs; otherwise falls back to fuzzy string matching on the paragraph text.
        """
        min_chars = int(self._semantic_cfg.get("min_chars", 100))
        sem_threshold = float(self._semantic_cfg.get("similarity_threshold", 0.92))
        embedder = self._get_embedder()

        paragraphs = text.split("\n\n")
        deduped: list[str] = []
        kept_vectors = []
        dropped = 0

        for p in paragraphs:
            p_clean = p.strip()
            if len(p_clean) < min_chars:
                deduped.append(p)
                continue

            is_duplicate = False

            if embedder is not None:
                import numpy as np

                vec = next(iter(embedder.embed([p_clean.lower()])))
                for saved_vec in kept_vectors:
                    denom = (np.linalg.norm(vec) * np.linalg.norm(saved_vec)) + 1e-9
                    similarity = float(np.dot(vec, saved_vec) / denom)
                    if similarity >= sem_threshold:
                        is_duplicate = True
                        break
                if not is_duplicate:
                    kept_vectors.append(vec)
            else:
                for saved_p in deduped:
                    if len(saved_p.strip()) >= min_chars:
                        similarity = fuzz.ratio(p_clean.lower(), saved_p.strip().lower())
                        if similarity >= threshold:
                            is_duplicate = True
                            break

            if is_duplicate:
                dropped += 1
            else:
                deduped.append(p)

        return "\n\n".join(deduped), dropped

    def _apply_nlp_redaction(self, text: str) -> tuple[str, dict]:
        """Uses Presidio to redact entities while respecting the custom medical allow-list.

        Returns the redacted text plus counts-only stats per entity type (no PHI/patient text),
        including how many hits fell below nlp_low_confidence_threshold, for the audit report.
        """
        results = self.analyzer.analyze(
            text=text, entities=["PERSON", "PHONE_NUMBER", "EMAIL_ADDRESS"], language="en"
        )

        filtered_results = [
            res
            for res in results
            if text[res.start : res.end].lower() not in self.allow_list
        ]

        stats: dict[str, dict[str, int]] = {}
        for res in filtered_results:
            entry = stats.setdefault(res.entity_type, {"count": 0, "low_confidence_count": 0})
            entry["count"] += 1
            if res.score < self.nlp_low_confidence_threshold:
                entry["low_confidence_count"] += 1

        operators = {
            "PERSON": OperatorConfig("replace", {"new_value": "[REDACTED_NAME]"}),
            "PHONE_NUMBER": OperatorConfig("replace", {"new_value": "[REDACTED_PHONE]"}),
            "EMAIL_ADDRESS": OperatorConfig("replace", {"new_value": "[REDACTED_EMAIL]"}),
        }

        anonymized = self.anonymizer.anonymize(
            text=text, analyzer_results=filtered_results, operators=operators
        ).text
        return anonymized, stats

    def clean(self, text: str) -> str:
        """Cleans `text` and also refreshes self.last_report with counts-only stats
        (no PHI/patient text) describing what was removed or redacted, for an audit trail.
        """
        t = text
        report: dict = {"chars_before": len(text)}

        emr_removed = 0
        for r in self.emr_meta_regex:
            t, n = r.subn("", t)
            emr_removed += n
        report["emr_line_metadata_removed"] = emr_removed

        boiler_removed = 0
        for r in self.boiler_regex:
            t, n = r.subn("", t)
            boiler_removed += n
        report["boilerplate_removed"] = boiler_removed

        phi_counts: dict[str, int] = {}
        for r, replacement in self.phi_regex:
            t, n = r.subn(replacement, t)
            if n:
                phi_counts[replacement] = phi_counts.get(replacement, 0) + n
        report["phi_pattern_redactions"] = phi_counts

        t, nlp_stats = self._apply_nlp_redaction(t)
        report["nlp_redactions"] = nlp_stats

        for r, replacement in self.literal_regex:
            t = r.sub(replacement, t)

        t = re.sub(r"[ \t]+$", "", t, flags=re.MULTILINE)
        t = re.sub(r"\n{3,}", "\n\n", t).strip()

        t, dup_notes_dropped = self._apply_duplicate_note_dedup(t)
        report["duplicate_notes_dropped"] = dup_notes_dropped

        t, dup_paragraphs_dropped = self._apply_fuzzy_deduplication(t)
        report["duplicate_paragraphs_dropped"] = dup_paragraphs_dropped
        report["semantic_dedup_used"] = self._embedder is not None

        for r in self.header_regex:
            t = r.sub(r"## \1", t)
        t = re.sub(r"^\s*[•\-*]\s+", "- ", t, flags=re.MULTILINE)

        report["chars_after"] = len(t)
        self.last_report = report

        if self.wrap_output:
            return f"<patient_chart>\n{t}\n</patient_chart>"
        return t


def process_file(file_path: Path, cleaner: MedicalCleaner, output_dir: Path, write_report: bool = False):
    """Processes a single text file and saves the output."""
    try:
        raw_text = file_path.read_text(encoding="utf-8")
        clean_text = cleaner.clean(raw_text)

        out_path = output_dir / f"{file_path.stem}_cleaned{file_path.suffix}"
        out_path.write_text(clean_text, encoding="utf-8")

        if write_report:
            report_path = output_dir / f"{file_path.stem}_report.json"
            report_path.write_text(json.dumps(cleaner.last_report, indent=2), encoding="utf-8")
    except Exception as e:
        print(f"Failed to process {file_path.name}: {e}")


def _print_report_summary(report: dict) -> None:
    """Prints a counts-only summary of a clean() report (no PHI/patient text)."""
    print("Summary:")
    print(f"  EMR metadata lines removed: {report.get('emr_line_metadata_removed', 0)}")
    print(f"  Boilerplate blocks removed: {report.get('boilerplate_removed', 0)}")

    phi = report.get("phi_pattern_redactions", {})
    if phi:
        breakdown = ", ".join(f"{label}: {count}" for label, count in phi.items())
        print(f"  Structured PHI redactions: {sum(phi.values())} ({breakdown})")

    for entity_type, stats in report.get("nlp_redactions", {}).items():
        low_conf = stats.get("low_confidence_count", 0)
        suffix = f", {low_conf} low-confidence" if low_conf else ""
        print(f"  {entity_type} redactions (NLP): {stats.get('count', 0)}{suffix}")

    dedup_method = "semantic" if report.get("semantic_dedup_used") else "fuzzy"
    print(f"  Duplicate note blocks dropped: {report.get('duplicate_notes_dropped', 0)}")
    print(f"  Duplicate paragraphs dropped ({dedup_method}): {report.get('duplicate_paragraphs_dropped', 0)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Clean and structure Epic EMR text for LLMs.")
    parser.add_argument("-f", "--file", type=str, help="Path to a single text file to clean.")
    parser.add_argument("-d", "--dir", type=str, help="Path to a directory of text files to clean.")
    parser.add_argument(
        "-o", "--out", type=str, default="cleaned_charts", help="Output directory for batch processing."
    )
    parser.add_argument(
        "--no-wrap",
        action="store_true",
        help="Omit <patient_chart> wrapper (plain text only).",
    )
    parser.add_argument(
        "--report",
        action="store_true",
        help="Write/print a counts-only cleaning summary (no PHI or patient text): what was "
        "removed or redacted, by category. File/dir modes write a <name>_report.json "
        "alongside the cleaned output; clipboard mode prints it to the terminal.",
    )

    args = parser.parse_args()
    cleaner = MedicalCleaner(wrap_output=not args.no_wrap)

    if args.dir:
        input_dir = Path(args.dir)
        output_dir = Path(args.out)
        output_dir.mkdir(exist_ok=True)

        files = list(input_dir.glob("*.txt"))
        if not files:
            print("No .txt files found in directory.")
            sys.exit(0)

        print(f"Batch processing {len(files)} files...")
        for file in tqdm(files, desc="Cleaning Charts"):
            process_file(file, cleaner, output_dir, write_report=args.report)
        print(f"Done! Outputs written to: {output_dir.resolve()}")

    elif args.file:
        file_path = Path(args.file)
        output_dir = Path(args.out)
        output_dir.mkdir(exist_ok=True)

        print(f"Processing {file_path.name}...")
        process_file(file_path, cleaner, output_dir, write_report=args.report)
        print(f"Done! Outputs written to: {output_dir.resolve()}")

    else:
        try:
            input_text = pyperclip.paste()
            if not input_text.strip():
                print("Clipboard is empty.")
                sys.exit(1)

            print("Processing clipboard text...")
            cleaned = cleaner.clean(input_text)
            pyperclip.copy(cleaned)

            print(f"Reduced from {len(input_text):,} to {len(cleaned):,} characters.")
            if args.report:
                _print_report_summary(cleaner.last_report)
            print("Cleaned text copied back to clipboard!")

        except Exception as e:
            print(f"Clipboard error: {e}", file=sys.stderr)
            sys.exit(1)
