"""v1.2 聊天感与 digest/usage 输出：compose_notice/compose_ping 语义关键字、mood 提示与 usage。"""
import sys

try:
    from helpers import SCRIPTS, TestEnv
except ImportError:
    from tests.helpers import SCRIPTS, TestEnv

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import mainlane  # noqa: E402


class TestV12Tone(TestEnv):
    def test_compose_notice_chat_style_semantics_and_mood_hint(self):
        msg = mainlane.compose_notice([{"subject": "交电费"}, {"subject": "取快递"}, {"subject": "第三条"}],
                                      "提醒他今天顺手办一下", {"band": "high", "tone_hint": "测试高心情提示"}, "测试主人")
        self.assertTrue(msg.startswith("[后台留意递话 · 这是系统内部消息，不是测试主人发的]"))
        self.assertIn("1~2 句", msg)
        self.assertIn("别念稿", msg)
        self.assertIn("别全倒", msg)
        self.assertIn("别把细节一口气全倒出来", msg)
        self.assertIn("测试主人问了你再展开", msg)
        self.assertIn("由头：交电费；取快递", msg)
        self.assertIn("想说的点：提醒他今天顺手办一下", msg)
        self.assertIn("心情提示：测试高心情提示", msg)
        self.assertIn("只回 [SILENT]", msg)
        self.assertIn("直接对测试主人说", msg)
        self.assertNotIn("涉及事项", msg)
        self.assertNotIn("第三条", msg)
        # 默认 high/low 兜底提示 & normal/None 不附加心情行
        hi = mainlane.compose_notice([{"subject": "A"}], "要点", {"band": "high"})
        self.assertIn("心情不错", hi)
        lo = mainlane.compose_notice([{"subject": "A"}], "要点", {"band": "low"})
        self.assertIn("有点蔫", lo)
        self.assertIn("短一点", lo)
        norm = mainlane.compose_notice([{"subject": "A"}], "要点", {"band": "normal", "tone_hint": "不该出现"})
        self.assertNotIn("心情提示", norm)
        self.assertNotIn("不该出现", norm)
        plain = mainlane.compose_notice([{"subject": "A"}], "要点", None)
        self.assertNotIn("心情提示", plain)
        self.assertIn("不是主人发的", plain)

    def test_compose_ping_chat_style_semantics_and_silent_exit(self):
        msg = mainlane.compose_ping("刚看到窗外下雨了", {"band": "low"}, "测试主人")
        self.assertTrue(msg.startswith("[后台留意递话 · 纯闲聊，不是测试主人发来的]"))
        self.assertIn("没有具体事情", msg)
        self.assertIn("1~2 句", msg)
        self.assertIn("别硬找话题", msg)
        self.assertIn("别像打卡", msg)
        self.assertIn("查岗", msg)
        self.assertIn("想说的点：刚看到窗外下雨了", msg)
        self.assertIn("心情提示", msg)
        self.assertIn("有点蔫", msg)
        self.assertIn("不想说就只回 [SILENT]", msg)
        plain = mainlane.compose_ping("随口搭句话")
        self.assertIn("不是主人发来的", plain)
        self.assertNotIn("心情提示", plain)
        self.assertIn("[SILENT]", plain)

    def test_digest_exposes_v12_outputs_and_usage(self):
        d = self.inproc_digest()
        self.assertIn("chat_budget", d)
        self.assertIn("ping", d)
        self.assertIn("outing", d)
        self.assertEqual(d["chat_budget"]["note"], "非正事主动开口上限；正事(utility/系统提醒回音)不占预算；预算只是上限，可 0 条")
        self.assertIn("charged_used", d["daily"])
        u = d["usage"]
        self.assertIn("ping_example", u)
        self.assertIn("send --ping --text", u["ping_example"])
        self.assertIn("digest.ping.go", u["ping_example"])
        self.assertNotIn("mood", u["apply_template"])
        self.assertIn("90", u["note"])
        self.assertIn("禁止调用 shell", u["note"])
        tpl = u["apply_template"]
        fields = set(tpl["add"][0].keys())
        self.assertTrue({"origin", "share_kind"} <= fields)
        self.assertIn("contract", tpl["decisions"][0])
        self.assertIn("quiet_hint", u)
