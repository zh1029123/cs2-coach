"""Provider-neutral strict JSON Schema derived from the report's Python model."""


def generation_schema(report_model):
    """Bound new output without narrowing the models used to read existing reports."""
    schema = report_model.model_json_schema()
    for name, limit in {"strengths": 2, "improvements": 1, "training": 1, "cases": 2,
                        "repeated": 1, "next_window": 1, "stable_strengths": 2}.items():
        if name in schema["properties"]:
            schema["properties"][name]["maxItems"] = limit
    # Structured generation follows property order. Write the summary after
    # selecting the findings so it can draw on the same concrete evidence.
    fields = schema["properties"]
    if "summary" in fields:
        fields["summary"] = fields.pop("summary")
    return schema


def strict_schema(report_model=None):
    if report_model is None:
        from .coach import CoachReport
        report_model = CoachReport
    schema = generation_schema(report_model)

    def visit(node):
        if isinstance(node, dict):
            node.pop('default', None)
            if node.get('type') == 'object':
                node['additionalProperties'] = False
                node['required'] = list(node.get('properties', {}))
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)
    visit(schema)
    return schema
