"""Stable, explicit cross-system category IDs. Existing marketplace paths survive."""
from commerce.taxonomy import TAXONOMY

CATEGORIES = {f'{parent}/{leaf}': f'catalog.{parent}.{leaf}'
              for parent, leaves in TAXONOMY.items() for leaf in leaves}
CATEGORIES.update({
    'electronics/smartphones': 'electronics.phones.smartphones',
    'electronics/tablets': 'electronics.tablets.android',
    'electronics/laptops': 'electronics.laptops.ultrabooks',
    'electronics/headphones': 'electronics.accessories.headphones',
    'groceries/rice': 'fmcg.food.rice',
    'household/detergent': 'fmcg.household.cleaning',
    'personal_care/soap': 'fmcg.personal_care.soap',
})
REVERSE_CATEGORIES = {path: leaf for leaf, path in CATEGORIES.items()}


def graph_category(path):
    # Existing custom inventory keeps its actual path; never relabel a listing
    # with the requested category merely to make it pass eligibility.
    return REVERSE_CATEGORIES.get(str(path), str(path).replace('.', '/', 1))
