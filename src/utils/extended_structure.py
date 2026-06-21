
from pydantic import BaseModel, Field, create_model

TYPE_MAP = {
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
    "list": list,
    "dict": dict
}

def create_model_from_json(fields_json, model_name="ExtendedKO") -> type:
    fields = {}
    system_prompt = None
    for field in fields_json:
        name = field["name"]
        if name == "system_prompt":
            system_prompt = field.get("description", "")
            continue
        typ = TYPE_MAP.get(field.get("type", "str"), str)
        desc = field.get("description", "")
        fields[name] = (typ, Field(..., description=desc))

    DynamicModel = create_model(model_name, __base__= BaseModel, **fields)
    return DynamicModel, system_prompt