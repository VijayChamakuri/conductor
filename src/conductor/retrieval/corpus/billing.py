def invoice_total(lines):
    return sum(line["cents"] for line in lines)
