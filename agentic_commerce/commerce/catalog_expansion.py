"""Curated product-type combinations for reproducible synthetic coverage.

Each department has ten product types and five applicable subtypes (50 leaves).
No numbered placeholder categories, scraped listings, or fabricated real reviews.
"""
DEPARTMENTS = {
    'baking': ('cake_pans muffin_pans loaf_pans pie_dishes tart_pans baking_trays cookie_cutters pastry_molds pudding_molds chocolate_molds', 'silicone stainless_steel aluminum nonstick ceramic', 800),
    'cookware_sets': ('frying_pans saucepans stockpots saute_pans casseroles woks griddles dutch_ovens braisers roasting_pans', 'cast_iron stainless_steel carbon_steel nonstick aluminum', 2500),
    'table_linen': ('tablecloths table_runners placemats napkins tea_towels dishcloths bread_basket_liners tray_liners coasters table_skirts', 'cotton linen polyester printed embroidered', 500),
    'bed_linen': ('bedsheets pillowcases duvet_covers bolster_covers cushion_covers bed_skirts fitted_sheets flat_sheets quilt_covers mattress_covers', 'cotton linen bamboo silk polyester', 1500),
    'window_furnishings': ('curtain_panels valances cafe_curtains door_curtains shower_curtains room_divider_curtains canopy_curtains kitchen_curtains balcony_curtains window_scarves', 'plain printed striped floral embroidered', 1200),
    'garden_containers': ('plant_pots hanging_planters window_boxes seedling_trays herb_planters bonsai_pots orchid_pots succulent_pots flower_tubs nursery_pots', 'plastic terracotta ceramic metal wooden', 650),
    'garden_tools': ('trowels cultivators rakes hoes weeders pruning_shears hedge_shears shovels spades bulb_planters', 'stainless_steel carbon_steel lightweight ergonomic telescopic', 1100),
    'travel_bags': ('backpacks duffel_bags tote_bags messenger_bags shoulder_bags waist_bags garment_bags shoe_bags toiletry_bags packing_cubes', 'nylon canvas polyester leather recycled_fabric', 2200),
    'office_organizers': ('pen_holders document_trays file_boxes magazine_holders desk_shelves bookends drawer_organizers letter_racks business_card_holders desktop_caddies', 'bamboo wooden metal plastic acrylic', 700),
    'notebooks_journals': ('notebooks journals diaries planners logbooks sketchbooks address_books recipe_books guest_books travel_journals', 'hardcover softcover spiral_bound ring_bound stitched', 350),
    'art_papers': ('watercolor_paper drawing_paper sketching_paper pastel_paper charcoal_paper calligraphy_paper origami_paper craft_paper tracing_paper printmaking_paper', 'white cream colored textured archival', 450),
    'craft_ribbons': ('gift_ribbons hair_ribbons floral_ribbons wreath_ribbons sewing_ribbons scrapbook_ribbons wedding_ribbons decorating_ribbons badge_ribbons bow_ribbons', 'satin grosgrain velvet organza cotton', 200),
    'pet_bedding': ('dog_beds cat_beds pet_mats crate_mats pet_blankets kennel_pads pet_cushions travel_pet_beds pet_sofa_covers pet_sleeping_bags', 'washable padded fleece waterproof reversible', 1600),
    'fitness_accessories': ('yoga_mats exercise_mats stretching_straps resistance_bands wrist_wraps ankle_straps lifting_straps knee_sleeves elbow_sleeves sweatbands', 'beginner professional lightweight compact travel', 950),
    'camping_equipment': ('tents sleeping_bags sleeping_mats camping_chairs camping_tables camp_kitchens hammocks camp_beds camping_shelters picnic_blankets', 'ultralight compact family backpacking all_weather', 4500),
    'cycling_apparel': ('cycling_jerseys cycling_shorts cycling_tights cycling_jackets cycling_vests cycling_gloves cycling_socks cycling_caps cycling_arm_warmers cycling_leg_warmers', 'summer winter reflective thermal breathable', 1800),
    'workwear': ('work_trousers work_shirts coveralls overalls work_jackets work_vests work_aprons work_coats work_shorts work_hoodies', 'cotton polyester canvas denim high_visibility', 1900),
    'bath_accessories': ('soap_dishes toothbrush_holders lotion_dispensers tumbler_cups cotton_jar_sets tissue_box_covers vanity_trays bathroom_caddies toilet_brush_holders bathroom_bins', 'ceramic plastic stainless_steel bamboo resin', 650),
    'home_decor': ('vases figurines candle_holders tealight_holders decorative_bowls decorative_plates incense_holders wall_plaques photo_frames trinket_boxes', 'wooden ceramic glass metal resin', 1400),
    'floor_coverings': ('area_rugs runners doormats bedside_rugs kitchen_mats bath_mats hallway_rugs living_room_rugs dining_room_rugs entryway_mats', 'cotton jute wool polyester polypropylene', 2000),
}


def expanded_categories():
    return {parent: [f'{variant}_{product}' for product in products.split() for variant in variants.split()]
            for parent, (products, variants, _) in DEPARTMENTS.items()}


def offers():
    """Exactly ten distinct stocked offers per new leaf, spread across ten sellers."""
    for department, leaves in expanded_categories().items():
        base = DEPARTMENTS[department][2]
        for leaf in leaves:
            variant = next(v for v in DEPARTMENTS[department][1].split() if leaf.startswith(v + '_'))
            for n in range(10):
                yield dict(id=f'expanded_{department}_{leaf}_{n:02}', category_id=f'{department}/{leaf}',
                    seller_id=f'expanded_{department}_{n:02}',
                    title=f'{leaf.replace("_", " ").title()} — Sample {n + 1}',
                    description=f'SYNTHETIC offer for {leaf.replace("_", " ")}. {variant.replace("_", " ")} construction or style.',
                    brand=f'Synthetic {department.replace("_", " ").title()}', model=f'{leaf} {n + 1}',
                    attributes=[variant.replace('_', ' ')], condition='new', color=['natural', 'white', 'black', 'blue', 'green'][n % 5],
                    currency='INR', price=float(base + n * max(50, base // 10)), stock=3 + n,
                    subcategory=leaf)


def extend_graph(nodes, edges):
    attrs = {a['id'] for a in nodes['Attribute']}
    sellers = set()
    for offer in offers():
        pid, seller, category = offer['id'], offer['seller_id'], offer['category_id']
        if seller not in sellers:
            sellers.add(seller)
            nodes['Vendor'].append(dict(id=seller, name='Synthetic ' + seller, rating=4.2))
            nodes['MarketplaceAgent'].append(dict(id=seller, name='Agent ' + seller, region='IN', reputation=4.2))
            edges['OPERATES_IN'].append(dict(start=seller, end='IN'))
            edges['SUPPLIED_BY'].append(dict(start=seller, end=seller))
            edges['HAS_POLICY'].append(dict(start=seller, end='returns_7'))
        nodes['Product'].append({k: v for k, v in offer.items() if k not in {'attributes', 'category_id', 'seller_id'}})
        edges['IN_CATEGORY'].append(dict(start=pid, end=category))
        edges['SELLS'].append(dict(start=seller, end=pid))
        edges['SOLD_BY'].append(dict(start=pid, end=seller, since='2026-10-11', price=offer['price']))
        for attribute in offer['attributes']:
            if attribute not in attrs:
                attrs.add(attribute)
                nodes['Attribute'].append(dict(id=attribute, name=attribute, type='feature', aliases=[]))
            edges['HAS_ATTRIBUTE'].append(dict(start=pid, end=attribute, weight=1.0))
