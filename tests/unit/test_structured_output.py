import pytest

from astrbot.core.interaction.expression_agent import (
    InteractionExpressionError,
    build_persona_expression_tool_parameters,
    extract_persona_expression_result,
)
from astrbot.core.interaction.persona_expression_types import (
    PERSONA_TENDENCY_DIMENSIONS,
)
from astrbot.core.interaction.structured_output import (
    build_native_persona_schema,
    build_persona_text_example,
    parse_persona_text,
    restore_native_optional_fields,
)
from astrbot.core.output_contract import (
    OutputContract,
    build_output_contract_fallback_prompt,
)

_TENDENCY_XML = """
<tendency>
  <Joy>0</Joy><Trust>1</Trust><Fear>2</Fear><Surprise>8</Surprise>
  <Sadness>7</Sadness><Disgust>0</Disgust><Anger>1</Anger><Anticipation>0</Anticipation>
</tendency>
""".strip()


def test_persona_json_example_passes_production_expression_parser():
    schema = build_persona_expression_tool_parameters()
    example = build_persona_text_example(schema, "json")
    result = extract_persona_expression_result(example, output_format="json")
    assert result.speech
    assert result.segments[0].actions == ["nod"]
    assert set(result.segments[0].tendency) == set(PERSONA_TENDENCY_DIMENSIONS)
    assert "effect_calls" not in parse_persona_text(example, "json")


def test_json_output_contract_fallback_keeps_schema_without_pretty_print_overhead():
    import json

    from astrbot.core.prompt.context_types import ContextPack
    from astrbot.core.prompt.render.engine import PromptRenderEngine
    from astrbot.core.prompt.render.interfaces import PromptRenderProfile
    from astrbot.core.prompt.targets import PromptTarget

    schema = build_persona_expression_tool_parameters()
    contract = OutputContract(mode="json_object", strict=True, schema=schema)
    fallback = build_output_contract_fallback_prompt(contract)
    schema_text = fallback.split("输出必须符合以下 JSON 结构：\n", 1)[1]
    rendered = PromptRenderEngine().render(
        ContextPack(),
        target=PromptTarget.PERSONA,
        profile=PromptRenderProfile(
            name="compact_schema", system_prompt="Return the configured object.",
            output_contract=contract,
        ),
    )

    assert json.loads(schema_text) == schema
    assert "\n  " not in schema_text
    assert len(schema_text) < len(json.dumps(schema, ensure_ascii=False, indent=2))
    assert rendered.system_prompt is not None
    assert schema_text in rendered.system_prompt


def test_restore_native_optional_fields_accepts_null_optional_persona_field():
    schema = build_native_persona_schema(build_persona_expression_tool_parameters())
    payload = {
        "turn_action": "reply",
        "segments": [
            {
                "speech": "嗯。",
                "actions": [],
                "tendency": None,
            }
        ],
    }

    assert restore_native_optional_fields(payload, schema) == {
        "turn_action": "reply",
        "segments": [
            {
                "speech": "嗯。",
                "actions": [],
            }
        ],
    }


def test_restore_native_optional_fields_preserves_loose_persona_field_value():
    schema = build_native_persona_schema(build_persona_expression_tool_parameters())
    payload = {
        "turn_action": "reply",
        "segments": [
            {
                "speech": "嗯。",
                "actions": [],
                "tendency": {"Joy": 4},
            }
        ],
    }

    assert restore_native_optional_fields(payload, schema) == payload


def test_json_persona_extraction_accepts_null_optional_tendency():
    import json

    contract = OutputContract(
        mode="json_object",
        strict=True,
        schema=build_persona_expression_tool_parameters(),
    )
    result = extract_persona_expression_result(
        json.dumps(
            {
                "turn_action": "reply",
                "segments": [
                    {
                        "speech": "嗯。",
                        "actions": [],
                        "tendency": None,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        output_contract=contract,
        output_format="json",
    )

    assert result.segments[0].tendency
    assert set(result.segments[0].tendency) == {
        "Joy",
        "Trust",
        "Fear",
        "Surprise",
        "Sadness",
        "Disgust",
        "Anger",
        "Anticipation",
    }


def test_parse_semantic_xml_persona_output():
    value = parse_persona_text(
        f"""
        <output>
          <turn_action>reply</turn_action>
          <segments>
            <segment>
              <speech>啊……怎么会这样？</speech>
              <actions><action>lower_head</action></actions>
              {_TENDENCY_XML}
            </segment>
          </segments>
        </output>
        """,
        "xml",
    )

    assert value["turn_action"] == "reply"
    assert value["segments"][0]["speech"] == "啊……怎么会这样？"
    assert value["segments"][0]["actions"] == ["lower_head"]
    assert value["segments"][0]["tendency"]["Surprise"] == 8


def test_parse_semantic_markdown_persona_output():
    value = parse_persona_text(
        """# output
## turn_action
> reply
## segments
### segment
#### speech
> 啊……怎么会这样？
#### actions
##### action
> lower_head
#### tendency
##### Joy
0
##### Trust
1
##### Fear
2
##### Surprise
8
##### Sadness
7
##### Disgust
0
##### Anger
1
##### Anticipation
0
""",
        "markdown",
    )

    assert value["turn_action"] == "reply"
    assert value["segments"][0]["speech"] == "啊……怎么会这样？"
    assert value["segments"][0]["actions"] == ["lower_head"]
    assert value["segments"][0]["tendency"]["Surprise"] == 8


@pytest.mark.parametrize("output_format", ["xml", "markdown"])
def test_semantic_text_parser_rejects_embedded_json(output_format):
    text = (
        '<output>{"turn_action":"reply"}</output>'
        if output_format == "xml"
        else '# output\n> {"turn_action":"reply"}'
    )
    with pytest.raises(ValueError):
        parse_persona_text(text, output_format)


def test_production_extractor_reports_text_format_errors_as_expression_errors():
    with pytest.raises(InteractionExpressionError) as exc_info:
        extract_persona_expression_result("# output\n> free text", output_format="markdown")

    assert exc_info.value.reason == "invalid_persona_expression_format"


def test_semantic_xml_parser_rejects_effect_calls_in_expression_output():
    with pytest.raises(ValueError, match="unexpected_fields:effect_calls"):
        parse_persona_text(
            """<output><turn_action>reply</turn_action><segments><segment>
<speech>嗯</speech><actions/><tendency>
<Joy>0</Joy><Trust>0</Trust><Fear>0</Fear><Surprise>0</Surprise>
<Sadness>0</Sadness><Disgust>0</Disgust><Anger>0</Anger><Anticipation>0</Anticipation>
</tendency></segment></segments><effect_calls><effect_call>
<name>demo.motion</name><arguments><emotion>focused</emotion></arguments><segment_index>0</segment_index>
</effect_call></effect_calls></output>""",
            "xml",
        )
