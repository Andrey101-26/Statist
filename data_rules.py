"""Text normalization only. No inferred product equivalence or unit conversion."""

import unicodedata


def normalize_name(value):
    return ' '.join(unicodedata.normalize('NFC', value).split())


def name_key(value):
    return normalize_name(value).casefold()


UNIT_ALIASES = {
    'шт.': ('шт', 'шт.', 'штука', 'штуки', 'штук'),
    'кг': ('кг', 'кг.', 'килограмм', 'килограммы', 'килограммов'),
    'г': ('г', 'г.', 'грамм', 'граммы', 'граммов'),
    'л': ('л', 'л.', 'литр', 'литры', 'литров'),
    'упак.': ('упак', 'упак.', 'упаковка', 'упаковки', 'упаковок'),
    'бут.': ('бут', 'бут.', 'бутылка', 'бутылки', 'бутылок'),
    'бан.': ('бан', 'бан.', 'банка', 'банки', 'банок'),
    'набор': ('набор', 'наборы', 'наборов'),
}
UNITS = {alias: canonical for canonical, aliases in UNIT_ALIASES.items() for alias in aliases}


def normalize_unit(value):
    normalized = normalize_name(value).casefold()
    return UNITS.get(normalized, normalized)
