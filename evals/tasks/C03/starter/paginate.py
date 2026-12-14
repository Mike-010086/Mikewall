def paginate(items, page, per_page):
    start = page * per_page
    return items[start:start + per_page]

def sort_records(records, key):
    return sorted(records, key=lambda r: r.get(key))
