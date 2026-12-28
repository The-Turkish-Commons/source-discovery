"""Built-in plugins.

Built-ins are registered through the same entry points as third-party plugins (see
``pyproject.toml``). ``BUILTIN_PLUGINS`` mirrors those entry points so the engine
still works when package metadata is unavailable; a test keeps both in sync.
"""

from __future__ import annotations

_P = "source_discovery.plugins"

BUILTIN_PLUGINS: dict[str, dict[str, str]] = {
    "discoverer": {
        "seeds": f"{_P}.discoverers.seeds:SeedsDiscoverer",
        "commoncrawl": f"{_P}.discoverers.commoncrawl:CommonCrawlDiscoverer",
        "wikidata": f"{_P}.discoverers.wikidata:WikidataDiscoverer",
        "ckan": f"{_P}.discoverers.ckan:CkanDiscoverer",
        "zenodo": f"{_P}.discoverers.zenodo:ZenodoDiscoverer",
        "huggingface": f"{_P}.discoverers.huggingface:HuggingFaceDiscoverer",
        "doaj": f"{_P}.discoverers.doaj:DoajDiscoverer",
        "internet_archive": f"{_P}.discoverers.internet_archive:InternetArchiveDiscoverer",
        "oai_pmh": f"{_P}.discoverers.oai_pmh:OaiPmhDiscoverer",
        "searxng": f"{_P}.discoverers.searxng:SearxngDiscoverer",
        "json_api": f"{_P}.discoverers.json_api:JsonApiDiscoverer",
        "outlinks": f"{_P}.discoverers.outlinks:OutlinksDiscoverer",
        "dataset_search": f"{_P}.discoverers.dataset_search:DatasetSearchDiscoverer",
        "dataset_scan": f"{_P}.discoverers.dataset_scan:DatasetScanDiscoverer",
    },
    "probe": {
        "page": f"{_P}.probes.page:PageProbe",
        "robots": f"{_P}.probes.robots:RobotsProbe",
        "html_meta": f"{_P}.probes.html_meta:HtmlMetaProbe",
        "license": f"{_P}.probes.license:LicenseProbe",
        "language": f"{_P}.probes.language:LanguageProbe",
        "quality": f"{_P}.probes.quality:QualityProbe",
        "volume": f"{_P}.probes.volume:VolumeProbe",
        "access": f"{_P}.probes.access:AccessProbe",
        "privacy": f"{_P}.probes.privacy:PrivacyProbe",
        "terms": f"{_P}.probes.terms:TermsProbe",
        "tdmrep": f"{_P}.probes.tdmrep:TdmRepProbe",
        "ai_txt": f"{_P}.probes.ai_txt:AiTxtProbe",
        "rsl": f"{_P}.probes.rsl:RslProbe",
        "declared": f"{_P}.probes.declared:DeclaredProbe",
        "archive": f"{_P}.probes.archive:ArchiveProbe",
        "content": f"{_P}.probes.content:ContentProbe",
    },
    "criterion": {
        "availability": f"{_P}.criteria.availability:AvailabilityCriterion",
        "robots": f"{_P}.criteria.robots:RobotsCriterion",
        "ai_optout": f"{_P}.criteria.ai_optout:AiOptOutCriterion",
        "license": f"{_P}.criteria.license:LicenseCriterion",
        "usage_rights": f"{_P}.criteria.usage_rights:UsageRightsCriterion",
        "language": f"{_P}.criteria.language:LanguageCriterion",
        "quality": f"{_P}.criteria.quality:QualityCriterion",
        "volume": f"{_P}.criteria.volume:VolumeCriterion",
        "privacy": f"{_P}.criteria.privacy:PrivacyCriterion",
        "access": f"{_P}.criteria.access:AccessCriterion",
        "domain": f"{_P}.criteria.domain:DomainCriterion",
        "freshness": f"{_P}.criteria.freshness:FreshnessCriterion",
        "rule": f"{_P}.criteria.rule:RuleCriterion",
    },
    "classifier": {
        "rules": f"{_P}.classifiers.rules:RulesClassifier",
        "license_family": f"{_P}.classifiers.license_family:LicenseFamilyClassifier",
        "domain_category": f"{_P}.classifiers.domain_category:DomainCategoryClassifier",
        "site_type": f"{_P}.classifiers.site_type:SiteTypeClassifier",
    },
    "prioritizer": {
        "weighted": f"{_P}.prioritizers.weighted:WeightedPrioritizer",
    },
    "reporter": {
        "json": f"{_P}.reporters.json_reporter:JsonReporter",
        "jsonl": f"{_P}.reporters.json_reporter:JsonLinesReporter",
        "csv": f"{_P}.reporters.csv_reporter:CsvReporter",
        "markdown": f"{_P}.reporters.markdown:MarkdownReporter",
        "html": f"{_P}.reporters.html:HtmlReporter",
    },
    "evidence_store": {
        "local": "source_discovery.evidence.store:LocalEvidenceStore",
    },
}
