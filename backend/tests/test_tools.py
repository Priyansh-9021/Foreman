import unittest
from unittest.mock import Mock, patch

from langchain_core.tools import tool

from foreman.llm import llm_client
from foreman.tools import ToolSpec, tool_registry


@tool
def count_words(text: str) -> int:
    """Count whitespace-delimited words in text."""
    return len(text.split())


@tool
def format_title(text: str) -> str:
    """Format text as a title."""
    return text.title()


class ToolRegistryTests(unittest.TestCase):
    def test_supports_an_empty_registry(self):
        self.assertEqual(tool_registry(), {})

    def test_keeps_tools_and_approval_flags_in_registration_order(self):
        word_counter = ToolSpec(count_words, requires_approval=False)
        title_formatter = ToolSpec(format_title)
        registry = tool_registry(iter([word_counter, title_formatter]))

        self.assertEqual(list(registry), ["count_words", "format_title"])
        self.assertIs(registry["count_words"].tool, count_words)
        self.assertFalse(registry["count_words"].requires_approval)
        self.assertTrue(registry["format_title"].requires_approval)
        with self.assertRaises(KeyError):
            _ = registry["unregistered"]
        with self.assertRaises(TypeError):
            registry["unregistered"] = word_counter

    def test_rejects_duplicate_names(self):
        duplicate = format_title.model_copy(update={"name": "count_words"})

        with self.assertRaisesRegex(ValueError, "'count_words' is already registered"):
            tool_registry([ToolSpec(count_words), ToolSpec(duplicate)])

    def test_rejects_blank_or_padded_names(self):
        for name in ("", " ", " count_words", "count_words "):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "must be nonempty"):
                tool_registry([ToolSpec(count_words.model_copy(update={"name": name}))])

    def test_rejects_invalid_entries_and_approval_values(self):
        cases = (
            (count_words, "ToolSpec"),
            (ToolSpec("count_words"), "LangChain tool"),
            (ToolSpec(count_words, requires_approval=None), "must be a boolean"),
        )
        for entry, message in cases:
            with self.subTest(entry=entry), self.assertRaisesRegex(TypeError, message):
                tool_registry([entry])

    @patch.dict("os.environ", {"OLLAMA_BASE_URL": "", "OLLAMA_MODEL": "", "LANGSMITH_TRACING": "false"})
    def test_binds_the_registered_schema_to_ollama_without_running_the_tool(self):
        ran = Mock(return_value=2)

        @tool("word_count")
        def count(text: str) -> int:
            """Count words in the provided text."""
            return ran(text)

        registry = tool_registry([ToolSpec(count, requires_approval=False)])
        bound = llm_client().bind_tools([spec.tool for spec in registry.values()])

        [schema] = bound.kwargs["tools"]
        function = schema["function"]
        self.assertEqual(function["name"], "word_count")
        self.assertEqual(function["description"], "Count words in the provided text.")
        self.assertEqual(function["parameters"]["properties"]["text"]["type"], "string")
        self.assertEqual(function["parameters"]["required"], ["text"])
        ran.assert_not_called()
        self.assertEqual(registry["word_count"].tool.invoke({"text": "one two"}), 2)
        ran.assert_called_once_with("one two")
