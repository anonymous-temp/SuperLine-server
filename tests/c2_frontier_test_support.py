"""Shared stand-ins for the C2 tests: scripted DeepSeek, platform mock, card/inbox stand-ins."""
import json

import httpx

GOOD = "研究对象是前列腺癌患者。结果显示相关指标有所改善。目前证据还需要更多研究确认。"


def deepseek_transport(rewrite_replies=None, yes=lambda title: True, calls=None, review=lambda candidate: True):
    """Answers the yes/no check and the rewrite; `rewrite_replies` is a list consumed in order (last repeats)."""
    replies = list(rewrite_replies or [GOOD])
    state = {"i": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        user = body["messages"][-1]["content"]
        sys_prompt = body["messages"][0]["content"]
        if "Review the candidate Chinese news summary" in sys_prompt:
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"accepted": review(json.loads(user)["candidate"])})}}]})
        if "抽取可画成图的事实" in sys_prompt:
            return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})
        if calls is not None:
            calls.append("check" if "JSON" in sys_prompt else "rewrite")
        if "JSON" in sys_prompt:
            title = next((l for l in user.splitlines() if l.startswith("资讯标题：")), "")
            out = json.dumps({"yes": bool(yes(title)), "why": "测试理由", "topic": "康复"}, ensure_ascii=False)
        else:
            out = replies[min(state["i"], len(replies) - 1)]
            state["i"] += 1
        return httpx.Response(200, json={"choices": [{"message": {"content": out}}]})
    return httpx.MockTransport(handler)
