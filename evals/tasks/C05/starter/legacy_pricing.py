"""Legacy pricing. Behaviour is load-bearing; downstream reports depend on it."""

def total(items, coupon_pct=0, coupon_fixed=0, tax_rate=0.0, member=False):
    subtotal = 0.0
    for price, qty in items:
        subtotal += price * qty
    if member:
        subtotal = subtotal * 0.95
    discount = subtotal * coupon_pct / 100.0
    if discount > 50.0:
        discount = 50.0
    subtotal = subtotal - discount - coupon_fixed
    if subtotal < 0:
        subtotal = 0.0
    shipping = 0.0 if subtotal >= 100.0 else 6.99
    if not items:
        shipping = 0.0
    tax = round(subtotal * tax_rate, 2)
    return round(subtotal + shipping + tax, 2)
