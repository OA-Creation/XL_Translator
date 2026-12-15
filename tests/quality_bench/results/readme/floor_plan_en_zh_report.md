{
  "schema_version": 2,
  "status": "completed_with_issues",
  "run_id": "run-20261215-090100-dc280bab",
  "pipeline_options": {
    "source_lang": "en",
    "target_lang": "zh",
    "skip_target_language": true,
    "keep_work_dxf": false,
    "include_block_text": true,
    "max_text_length": 12000,
    "verify_roundtrip": true,
    "scan_replacement_chars": true,
    "check_entity_counts": true,
    "scan_residual": true,
    "copy_related_files": false,
    "fit_layout": true,
    "fit_default_scale": 1.0,
    "fit_min_scale": 0.4,
    "locked_blocks": [],
    "locked_layers": [],
    "display_mode": "translation",
    "layered_default": "bilingual",
    "layered_lock_others": false,
    "translation_font": "compatible",
    "output_version": "source",
    "outside_order": [
      "below",
      "right",
      "left",
      "above"
    ],
    "shrink_source": true,
    "notes_layout_mode": "auto",
    "bilingual_v3": true
  },
  "output_dir": "/private/var/folders/jn/h2s6tv791h76hrvb66f711gm0000gn/T/readme-samples-tz7alqnb/floor_plan_en_dxf",
  "translated_dir": "/private/var/folders/jn/h2s6tv791h76hrvb66f711gm0000gn/T/readme-samples-tz7alqnb/floor_plan_en_dxf",
  "publication_dir": "/private/var/folders/jn/h2s6tv791h76hrvb66f711gm0000gn/T/readme-samples-tz7alqnb/floor_plan_en_dxf",
  "review_dir": "/private/var/folders/jn/h2s6tv791h76hrvb66f711gm0000gn/T/readme-samples-tz7alqnb/app-data/logs/process/1797325260313780000-cad-e3cecec770e445ea90c0c5994289c490/.cad-review",
  "checkpoint_path": "/private/var/folders/jn/h2s6tv791h76hrvb66f711gm0000gn/T/readme-samples-tz7alqnb/app-data/logs/process/1797325260313780000-cad-e3cecec770e445ea90c0c5994289c490/.cad-checkpoint.json",
  "files": [
    {
      "name": "floor_plan_en.dxf",
      "file_id": "3e031352c2bba15338101c6c5333f74242b396fe8bf84b72307f23e1970357e3",
      "source_path": "/private/var/folders/jn/h2s6tv791h76hrvb66f711gm0000gn/T/readme-samples-tz7alqnb/floor_plan_en_dxf/floor_plan_en.dxf",
      "output_path": "/private/var/folders/jn/h2s6tv791h76hrvb66f711gm0000gn/T/readme-samples-tz7alqnb/floor_plan_en_dxf/floor_plan_en_简体中文.dxf",
      "work_dxf": "/var/folders/jn/h2s6tv791h76hrvb66f711gm0000gn/T/xl-cad-zvb5ew3z/floor_plan_en_translated.dxf",
      "manifest_path": "/private/var/folders/jn/h2s6tv791h76hrvb66f711gm0000gn/T/readme-samples-tz7alqnb/app-data/logs/process/1797325260313780000-cad-e3cecec770e445ea90c0c5994289c490/floor_plan_en_简体中文.dxf.manifest.json",
      "report_path": "/private/var/folders/jn/h2s6tv791h76hrvb66f711gm0000gn/T/readme-samples-tz7alqnb/app-data/logs/process/1797325260313780000-cad-e3cecec770e445ea90c0c5994289c490/floor_plan_en_简体中文.dxf.report.json",
      "summary_path": "/private/var/folders/jn/h2s6tv791h76hrvb66f711gm0000gn/T/readme-samples-tz7alqnb/app-data/logs/process/1797325260313780000-cad-e3cecec770e445ea90c0c5994289c490/floor_plan_en_简体中文.dxf.summary.md",
      "work_evidence_dir": "",
      "status": "needs_review",
      "stats": {
        "candidate_entities": 158,
        "changed": 51,
        "kept_units": 62,
        "memory_hits": 2,
        "glossary_hits": 0,
        "ai_translated": 56,
        "untranslated": 0,
        "replacement_characters": 0,
        "residual_foreign_text_count": 2,
        "unsupported_entities": 0,
        "unknown_entity_count": 0,
        "layout_fitted": 0,
        "layout_unresolved": 0,
        "content_lost": 0,
        "term_not_applied": 0
      },
      "unresolved": []
    }
  ],
  "issues": [
    {
      "file": "floor_plan_en.dxf",
      "type": "model_review_accepted",
      "severity": "resolved",
      "count": 2,
      "problem": "2 处未通过自动检查，经复查意思一致，已采用",
      "sources": [
        {
          "source": "FM A1021",
          "translation": "FM A1021",
          "reason": "FM A1021是型号或代号，按惯例原样保留即可，程序提示属于误判。"
        },
        {
          "source": "FM B1021",
          "translation": "FM B1021",
          "reason": "FM B1021是型号或代号，按惯例原样保留即可，程序提示属于误判。"
        }
      ]
    },
    {
      "file": "floor_plan_en.dxf",
      "severity": "needs_review",
      "reason": "residual_foreign_text",
      "count": 2,
      "problem": "有 2 处译文中仍夹有未翻译的原文"
    }
  ],
  "report": "/private/var/folders/jn/h2s6tv791h76hrvb66f711gm0000gn/T/readme-samples-tz7alqnb/app-data/logs/process/1797325260313780000-cad-e3cecec770e445ea90c0c5994289c490/report.json",
  "manifest": "/private/var/folders/jn/h2s6tv791h76hrvb66f711gm0000gn/T/readme-samples-tz7alqnb/app-data/logs/process/1797325260313780000-cad-e3cecec770e445ea90c0c5994289c490/manifest.json"
}