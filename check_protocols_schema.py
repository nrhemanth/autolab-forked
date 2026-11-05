import json

d = json.load(open("openapi.json", encoding="utf-8"))
op = d["paths"]["/protocols"]["post"]
print(json.dumps(op["requestBody"], indent=2, ensure_ascii=False))

schemas = d["components"]["schemas"]


def find_refs(obj, out):
    if isinstance(obj, dict):
        if "$ref" in obj:
            out.add(obj["$ref"].split("/")[-1])
        for v in obj.values():
            find_refs(v, out)
    elif isinstance(obj, list):
        for v in obj:
            find_refs(v, out)


refs = set()
find_refs(op["requestBody"], refs)
for name in refs:
    print("====", name, "====")
    print(json.dumps(schemas.get(name, "NOT FOUND"), indent=2, ensure_ascii=False))
