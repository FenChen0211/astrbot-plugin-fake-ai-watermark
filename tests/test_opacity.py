import importlib
import json
import logging
import sys
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image


PLUGIN_DIR = Path(__file__).resolve().parents[1]


class OpacityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data_dir = Path(temp.name)
        self.background = Image.new("RGB", (256, 256), (127, 127, 127))
        with BytesIO() as buffer:
            self.background.save(buffer, format="PNG")
            self.image_data = buffer.getvalue()

        class Star:
            def __init__(self, context):
                self.context = context

        def decorator(*args, **kwargs):
            return lambda obj: obj

        self.image_component = SimpleNamespace
        api = ModuleType("astrbot.api")
        api.logger = logging.getLogger(__name__)
        api.AstrBotConfig = dict
        api.message_components = SimpleNamespace(Image=self.image_component)
        package = ModuleType("_watermark_test_plugin")
        package.__path__ = [str(PLUGIN_DIR)]
        modules = {
            package.__name__: package,
            "astrbot": ModuleType("astrbot"),
            "astrbot.api": api,
            "astrbot.api.event": SimpleNamespace(
                AstrMessageEvent=object,
                filter=SimpleNamespace(event_message_type=decorator),
            ),
            "astrbot.api.star": SimpleNamespace(
                Context=object,
                Star=Star,
                StarTools=SimpleNamespace(get_data_dir=lambda name: self.data_dir),
                register=decorator,
            ),
            "astrbot.core.star.filter.event_message_type": SimpleNamespace(
                EventMessageType=SimpleNamespace(ALL=object()),
            ),
        }
        module_patch = patch.dict(sys.modules, modules)
        module_patch.start()
        self.addCleanup(module_patch.stop)
        self.plugin_class = importlib.import_module(
            package.__name__ + ".main"
        ).FakeAIWatermarkPlugin

    async def render(self, plugin, command):
        plugin.network_utils.download_image = AsyncMock(return_value=self.image_data)
        image = self.image_component(url="https://example.com/input.png")
        event = SimpleNamespace(
            message_str=command,
            get_messages=lambda: [image],
            chain_result=lambda chain: chain,
            plain_result=self.fail,
        )
        results = []
        async for chain in plugin.handle_plain_commands(event):
            with Image.open(chain[0].file) as output:
                results.append(output.tobytes())
        self.assertEqual(len(results), 1)
        return results[0]

    async def test_reloaded_plugin_uses_saved_opacity_for_each_command(self):
        # The loader injects plugin config separately from its shared context.
        context = SimpleNamespace(config={"gemini_opacity": 0, "doubao_opacity": 0})
        config_path = self.data_dir / "saved_config.json"
        background = self.background.tobytes()
        for gemini, doubao in [(0.0, 1.0), (1.0, 0.0)]:
            with self.subTest(gemini=gemini, doubao=doubao):
                config_path.write_text(
                    json.dumps({"gemini_opacity": gemini, "doubao_opacity": doubao}),
                    encoding="utf-8",
                )
                plugin = self.plugin_class(
                    context=context,
                    config=json.loads(config_path.read_text(encoding="utf-8")),
                )
                for command, opacity in [("gemini水印", gemini), ("豆包水印", doubao)]:
                    pixels = await self.render(plugin, command)
                    self.assertEqual(pixels == background, opacity == 0, command)

    async def test_missing_values_use_schema_defaults(self):
        schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8"))
        defaults = {key: field["default"] for key, field in schema.items()}
        context = SimpleNamespace(config={"gemini_opacity": 0, "doubao_opacity": 0})
        default_plugin = self.plugin_class(context=context)
        configured_plugin = self.plugin_class(context=context, config=defaults)
        for command in ("gemini水印", "豆包水印"):
            with self.subTest(command=command):
                default_pixels = await self.render(default_plugin, command)
                self.assertNotEqual(default_pixels, self.background.tobytes())
                self.assertEqual(
                    default_pixels, await self.render(configured_plugin, command)
                )

    def test_schema_allows_full_opacity_range(self):
        schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8"))
        for key in ("gemini_opacity", "doubao_opacity"):
            with self.subTest(key=key):
                self.assertEqual(schema[key]["type"], "float")
                self.assertEqual((schema[key]["min"], schema[key]["max"]), (0.0, 1.0))

    async def test_fractional_opacity_blends_pixels(self):
        plugin = self.plugin_class(
            context=SimpleNamespace(),
            config={"gemini_opacity": 0.5, "doubao_opacity": 0.25},
        )
        # A solid white watermark over RGB(127,127,127).
        plugin.image_processor.load_watermark = lambda _: Image.new(
            "RGBA", (1, 1), "white"
        )
        for command, point, value in [
            ("gemini水印", (223, 223), 191),
            ("豆包水印", (220, 245), 159),
        ]:
            with self.subTest(command=command):
                pixels = await self.render(plugin, command)
                result = Image.frombytes("RGB", self.background.size, pixels)
                self.assertEqual(result.getpixel(point), (value,) * 3)
                self.assertEqual(result.getpixel((0, 0)), (127, 127, 127))
