"""Required first lines for model replies whose first value is the answer."""
OBJECT_FIRST = ("Your reply must begin with the JSON object and nothing else before it. "
                "Put any explanation after the JSON.\n")
ARRAY_FIRST = OBJECT_FIRST.replace("JSON object", "JSON array")
TREE_FIRST = OBJECT_FIRST + 'Put the entire numbered tree in the "task_tree" string.\n'
ADEQUACY_FIRST = "Start at the first character with Yes or No. No preamble.\n"
