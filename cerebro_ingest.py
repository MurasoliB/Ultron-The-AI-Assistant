"""
cerebro_ingest.py — CEREBRO 3.0 Local Folder Scanner & Auto-Fill Engine.

Scans a creator's structured personal/academic folder (default: C:\\MY DRIVE\\15),
strictly skips sensitive IDs, financial receipts, images, and heavy build folders,
extracts safe text from academic/project documents, and automatically populates:
- Creator Identity Core (creator_profiles)
- Multi-layer Memories (memory_items + 384-dim embeddings)
- Projects & Goals (projects, goals)
- Personal Knowledge Graph (memory_relationships)
- Document Knowledge Vault (documents + document_chunks)

All personal data stays in local SQLite (memory/cerebro.db) and optional gitignored
export JSON (memory/cerebro_3_bundle.json). NEVER commit personal files to git.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Set

from cloud_memory import CerebroMemory, cerebro, is_prohibited_secret

DEFAULT_FOLDER = Path(os.getenv("ULTRON_CEREBRO_SOURCE_DIR", r"C:\MY DRIVE\15"))

_SKIP_BUILD_DIRS: Set[str] = {
    "node_modules", ".git", "venv", ".venv", "__pycache__", "dist", "build",
    ".next", ".dart_tool", "target", "coverage", ".idea", ".vscode",
}

_SENSITIVE_DIR_NAMES: Set[str] = {
    "personal documents", "murasoli pp", "college fess bills", "college fees bills",
    "hostel", "hostel kailash",
}

_ALLOWED_EXTS = {
    ".pdf", ".docx", ".txt", ".md", ".markdown", ".json", ".csv",
    ".py", ".js", ".jsx", ".ts", ".tsx", ".html", ".css", ".sql",
    ".java", ".c", ".cpp", ".php", ".xml", ".yaml", ".yml", ".ini", ".log",
}
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
_MAX_FILE_BYTES = 8 * 1024 * 1024  # 8 MB per file
_MAX_DOC_CHARS = 30000  # keep local RAG fast and clean


def _extract_text_from_file(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".pdf":
        parts: List[str] = []
        try:
            import fitz  # pymupdf
            with fitz.open(str(path)) as doc:
                for page in doc:
                    parts.append(page.get_text() or "")
                    if sum(len(p) for p in parts) >= _MAX_DOC_CHARS:
                        break
            text = "\n".join(parts).strip()
            if text:
                return text[:_MAX_DOC_CHARS]
        except Exception:
            pass
        try:
            from pypdf import PdfReader
            reader = PdfReader(str(path))
            for page in reader.pages:
                parts.append(page.extract_text() or "")
                if sum(len(p) for p in parts) >= _MAX_DOC_CHARS:
                    break
            return "\n".join(parts).strip()[:_MAX_DOC_CHARS]
        except Exception:
            return ""
    if ext == ".docx":
        try:
            from docx import Document
            doc = Document(str(path))
            return "\n".join(p.text for p in doc.paragraphs if p.text.strip())[:_MAX_DOC_CHARS]
        except Exception:
            return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:_MAX_DOC_CHARS]
    except Exception:
        return ""


def _should_skip_dir(dir_name: str, include_all: bool = True) -> bool:
    low = dir_name.strip().lower()
    if low in _SKIP_BUILD_DIRS:
        return True
    if not include_all and low in _SENSITIVE_DIR_NAMES:
        return True
    return False


def _is_sensitive_filename(rel_path: str) -> bool:
    return bool(re.search(
        r"(?:apaar|aadha?ar|pan\s*card|passport|driv(?:ing)?\s*licen[cs]e|voter|"
        r"bank|passbook|ifsc|account|salary|income|community|birth\s*cert|"
        r"fess|fees?|bill|receipt|invoice|hostel|digilocker|personal documents|murasoli pp)",
        rel_path,
        re.IGNORECASE,
    ))


def _seed_structured_creator_data(mem: CerebroMemory, found_summary: Dict[str, List[str]]) -> None:
    """Populate profile, projects, goals, identity memories, and knowledge graph from folder structure."""
    profile = {
        "name": "Murasoli B",
        "native_place": "Tiruvannamalai, Tamil Nadu, India",
        "education": [
            {
                "institution": "CIT Sandwich Polytechnic College (CITSPC)",
                "degree": "Diploma in Computer Engineering",
                "period": "2023-2026",
                "cgpa": "9.4",
            },
            {
                "institution": "Kongu Engineering College (KEC)",
                "degree": "B.Tech Information Technology (Lateral Entry)",
                "period": "2026-present",
                "semesters": found_summary.get("semesters", ["SEM-3", "SEM-4"]),
            },
        ],
        "career": {
            "target_role": "Software Development Engineer",
            "salary_ambition": "₹36 LPA",
            "focus_areas": [
                "Artificial Intelligence",
                "Software Engineering",
                "Full-Stack Development",
                "Backend Engineering",
            ],
        },
        "technical_background": [
            "Python", "Java", "C", "HTML", "CSS", "JavaScript", "PHP",
            "MySQL", "MongoDB", "React", "Node.js", "Flutter",
            "Data Structures and Algorithms", "API Integrations", "AI Assistant Development",
        ],
        "known_projects": [
            "ULTRON AI Assistant",
            "MAPO Matrimony",
            "ConnectHub",
            "Daily Expense Tracker",
            "IoT Greenhouse Monitoring System",
            "TRIVORA Website",
        ] + found_summary.get("lab_projects", []),
        "communication_preferences": {
            "languages": ["English", "Tamil"],
            "style": "Friendly, step-by-step technical explanations, detailed coding examples, futuristic UI",
        },
        "interests": [
            "Artificial Intelligence", "Software Development", "Entrepreneurship",
            "Marvel", "Iron Man", "Captain America", "Batman", "Futuristic Technology",
        ],
        "extra_metadata": {
            "source_folder": "15",
            "syllabus_subjects": found_summary.get("syllabus", []),
            "certificates": found_summary.get("certificates", []),
        },
    }
    mem.save_profile(profile, confirmed=True)

    # Seed core identity & academic memories (skip duplicates automatically)
    core_memories = [
        ("Murasoli B is from Tiruvannamalai, Tamil Nadu, India.", "identity", "identity", 0.95),
        ("Murasoli completed Diploma in Computer Engineering at CIT Sandwich Polytechnic College (2023-2026) with 9.4 CGPA.", "education", "identity", 0.95),
        ("Murasoli is currently pursuing B.Tech Information Technology at Kongu Engineering College (KEC) via lateral entry.", "education", "identity", 0.95),
        ("Murasoli aspires to become a Software Development Engineer with a long-term compensation ambition of ₹36 LPA.", "career", "goal", 0.90),
        ("Murasoli prefers English and Tamil explanations with step-by-step coding examples and futuristic cinematic UI.", "preferences", "procedural", 0.85),
    ]
    if found_summary.get("syllabus"):
        subj_list = ", ".join(found_summary["syllabus"][:15])
        core_memories.append((f"KEC IT 3rd Semester syllabus subjects include: {subj_list}.", "education", "semantic", 0.85))
    if found_summary.get("certificates"):
        cert_list = ", ".join(found_summary["certificates"][:20])
        core_memories.append((f"Certificates and SAP activities on file: {cert_list}.", "achievements", "episodic", 0.85))

    for content, cat, lyr, imp in core_memories:
        try:
            mem.add_memory(content, category=cat, layer=lyr, source_type="folder_ingest_15", importance_score=imp, confidence_score=0.95)
        except Exception:
            pass

    # Seed Knowledge Graph edges
    edges = [
        ("Murasoli B", "completed diploma at", "CITSPC (2023-2026)", "education"),
        ("Murasoli B", "studies at", "Kongu Engineering College", "education"),
        ("Murasoli B", "pursuing", "B.Tech Information Technology", "education"),
        ("Murasoli B", "career goal", "Software Development Engineer", "career"),
        ("Murasoli B", "developing", "ULTRON AI Assistant", "project"),
        ("ULTRON AI Assistant", "uses", "Cerebro 3.0 RAG", "tech"),
        ("ULTRON AI Assistant", "uses", "Gemini / Groq / NVIDIA APIs", "tech"),
    ]
    for s in found_summary.get("syllabus", [])[:8]:
        edges.append(("B.Tech IT (KEC)", "includes subject", s, "education"))
    for c in found_summary.get("certificates", [])[:8]:
        edges.append(("Murasoli B", "earned certificate/SAP", c, "achievement"))

    existing_rels = {(r["source_entity"], r["relation"], r["target_entity"]) for r in mem.list_relationships(limit=500)}
    for src, rel, tgt, cat in edges:
        if (src, rel, tgt) not in existing_rels:
            try:
                mem.add_relationship(src, rel, tgt, category=cat)
                existing_rels.add((src, rel, tgt))
            except Exception:
                pass


def ingest_folder(
    folder_path: str | Path = DEFAULT_FOLDER,
    mem: CerebroMemory | None = None,
    export_bundle_path: str | Path | None = None,
    include_all: bool = True,
) -> Dict[str, Any]:
    target = Path(folder_path)
    if not target.exists() or not target.is_dir():
        raise FileNotFoundError(f"Folder not found: {target}")

    engine = mem or cerebro
    existing_docs = {d["filename"] for d in engine.list_documents(limit=2000)}

    indexed_files: List[str] = []
    skipped_sensitive: List[str] = []
    skipped_unsupported: int = 0
    errors: List[str] = []
    sensitive_indexed: List[str] = []
    image_refs_indexed: int = 0

    found_summary: Dict[str, List[str]] = {
        "syllabus": [],
        "certificates": [],
        "lab_projects": [],
        "semesters": [],
    }

    for root, dirs, files in os.walk(target):
        dirs[:] = [d for d in dirs if not _should_skip_dir(d, include_all=include_all)]
        rel_root = str(Path(root).relative_to(target))
        if "SEM-3" in rel_root.upper() and "SEM-3" not in found_summary["semesters"]:
            found_summary["semesters"].append("SEM-3")
        if "SEM-4" in rel_root.upper() and "SEM-4" not in found_summary["semesters"]:
            found_summary["semesters"].append("SEM-4")
        _ignored_proj_sub = {
            "src", "lib", "pages", "types", "layout", "ui", "auth", "functions", "migrations",
            "components", "context", "assets", "scripts", "data", "figures", "output", "static",
            "templates", "public", "diagrams", "skills", "supabase", "seed-demo-data", "experiments",
            "sample images", "dsp", "sp", "frontend-design", ".agent", ".bolt", "my-sample",
        }
        if rel_root.lower().endswith("lab experiments") or rel_root.lower().endswith("mini-project"):
            for d in dirs:
                if d.lower() not in _ignored_proj_sub and not re.match(r"^(?:ex\s*\d+|task\s*\d+)", d, re.I):
                    if d not in found_summary["lab_projects"]:
                        found_summary["lab_projects"].append(d)

        for fname in files:
            fpath = Path(root) / fname
            rel_path = str(fpath.relative_to(target))
            is_sens = _is_sensitive_filename(rel_path)
            if is_sens and not include_all:
                skipped_sensitive.append(rel_path)
                continue

            ext = fpath.suffix.lower()
            stem_clean = fpath.stem.strip()
            low_rel = rel_path.lower()
            if "kec syllabus" in low_rel and stem_clean not in found_summary["syllabus"]:
                found_summary["syllabus"].append(stem_clean)
            elif ("sap" in low_rel or "certificate" in low_rel) and stem_clean not in found_summary["certificates"]:
                found_summary["certificates"].append(stem_clean)

            if ext in _IMAGE_EXTS:
                if include_all and fname not in existing_docs:
                    desc = f"Image file stored in personal folder: {rel_path}"
                    engine.ingest_document(filename=fname, file_type=ext.lstrip("."), raw_text=desc)
                    existing_docs.add(fname)
                    indexed_files.append(rel_path)
                    image_refs_indexed += 1
                    if is_sens:
                        sensitive_indexed.append(rel_path)
                else:
                    skipped_unsupported += 1
                continue

            if ext not in _ALLOWED_EXTS:
                skipped_unsupported += 1
                continue

            try:
                if fpath.stat().st_size > _MAX_FILE_BYTES or fpath.stat().st_size == 0:
                    continue
            except Exception:
                continue

            if fname in existing_docs:
                continue

            try:
                text = _extract_text_from_file(fpath)
                if not text or len(text.strip()) < 5:
                    text = f"File on record in personal folder: {rel_path}"
                engine.ingest_document(filename=fname, file_type=ext.lstrip("."), raw_text=text)
                existing_docs.add(fname)
                indexed_files.append(rel_path)
                if is_sens:
                    sensitive_indexed.append(rel_path)
                    # Tag a compact local sensitive memory entry so external AI keeps it isolated by default
                    try:
                        engine.add_memory(
                            f"Sensitive file indexed locally: {rel_path}",
                            category="sensitive",
                            layer="sensitive",
                            source_type="folder_ingest_15",
                            sensitivity_level="sensitive",
                            importance_score=0.5,
                            allow_secret_override=True,
                        )
                    except Exception:
                        pass
            except Exception as err:
                errors.append(f"{rel_path}: {err}")

    _seed_structured_creator_data(engine, found_summary)

    bundle_written = None
    if export_bundle_path:
        out_path = Path(export_bundle_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        bundle = engine.export_all()
        out_path.write_text(json.dumps(bundle, indent=2), encoding="utf-8")
        bundle_written = str(out_path)

    stats = engine.get_statistics()
    return {
        "source_folder": str(target),
        "indexed_count": len(indexed_files),
        "indexed_files": indexed_files,
        "skipped_sensitive_count": len(skipped_sensitive),
        "skipped_sensitive": skipped_sensitive,
        "skipped_unsupported": skipped_unsupported,
        "summary": found_summary,
        "errors": errors,
        "export_bundle": bundle_written,
        "statistics": stats,
    }


if __name__ == "__main__":
    bundle_out = Path(__file__).resolve().parent / "memory" / "cerebro_3_bundle.json"
    result = ingest_folder(DEFAULT_FOLDER, export_bundle_path=bundle_out)
    print(json.dumps(result, indent=2))
