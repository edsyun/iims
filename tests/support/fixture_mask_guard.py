#!/usr/bin/env python3
"""fixture 写出前统一脱敏守卫（DevOps 侧关卡，对应测试 TC-ENV-18/19）。

规则：任何 fixture 文件落盘（或复核已落盘文件）前必须通过本守卫——
  1) 裸 IPv4/IPv6 字串一律拒绝（含 Pod 网段、节点网段）；
  2) JWT（eyJ 前缀）拒绝；
  3) 命中即非零退出，禁止写出/要求替换后重跑。
manifest 三条红线（IP→占位、managedFields 剔除、podIP/hostIP 剔除）之外，
本守卫是"合成件与 verbatim 件同一条关卡"的机器化：任何脚本路径都不得绕过。

用法：python3 fixture_mask_guard.py <文件1> <文件2> ...
退出码：0=全部干净；1=存在违规（打印文件名与命中计数，不打印值）；
        2=未给文件参数（拒绝执行，不代表通过——这是防裸调用被误当绿的钉死行为，
          TC-ENV-19 锚定的正是"无参必须非 0"，请勿"顺手修成 0"）。
"""
import re
import sys

IPV4 = re.compile(r"(?<![\d.])\b\d{1,3}(?:\.\d{1,3}){3}\b(?![\d.])")
IPV6 = re.compile(r"(?<![\w:])\b(?:[0-9a-fA-F]{1,4}:){2,7}[0-9a-fA-F]{1,4}\b(?![\w:])")
JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


def violations(path):
    text = open(path, encoding="utf-8").read()
    # 被 IPV4 命中的四段数字串一律视为地址、不豁免：fixture 中合法版本串最多 3 段
    #（如 8.2.1 / 1.25.16），正则的前后否定已排除版本号粘连形态。
    bad = len(IPV4.findall(text))
    bad += len(IPV6.findall(text))
    bad += len(JWT.findall(text))
    return bad


def main(argv):
    files = argv[1:]
    if not files:
        print("usage: fixture_mask_guard.py <file>...", file=sys.stderr)
        return 2
    rc = 0
    for f in files:
        n = violations(f)
        if n:
            print(f"REJECT {f}: {n} violations (IP/JWT) — 不得落盘/须替换后重跑")
            rc = 1
        else:
            print(f"PASS   {f}")
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv))
