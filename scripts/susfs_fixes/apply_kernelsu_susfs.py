#!/usr/bin/env python3
"""为原生 KernelSU (tiann/KernelSU) 添加 SUSFS 支持。

tiann/KernelSU 结构随提交而变化，本脚本采用宽松匹配与多候选回退，
尽量在上游结构变动时仍能正确集成 SUSFS：

- kernel/core/init.c: 添加 #include <linux/susfs.h>，替换 hook 初始化为 susfs_init()，
  移除 ksu_late_loaded / ksu_bundled / x86_guard 块，守卫已从 Kbuild 移除的 hook 清理函数。
- kernel/Kconfig: 插入完整的 KSU_SUSFS 菜单（嵌套在 menu "KernelSU" 内），
  移除 config KSU 的 depends on KPROBES && EXT4_FS，移除 config KSU_X86_PATCH_SYSCALL_DISPATCHER。
- kernel/Kbuild: 移除与 SUSFS 冲突的 hook 编译单元及 KSU_X86_PATCH_SYSCALL_DISPATCHER 块。
- kernel/Makefile: 添加 SUSFS_VERSION 信息块。
- ksud.h / ksud_integration.c / boot_event.c: 移除 ksu_stop_input_hook_runtime 残留。

simonpunk/susfs4ksu 的补丁针对 flat kernel/ksu.c，与 tiann/KernelSU 结构不匹配，
故直接修改源码。如果无法自动集成，则返回非零退出码以便上层回退到手工 sed。
"""

import re
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# 路径解析：从命令行参数获取 KernelSU 根目录，向后兼容硬编码路径
# 接受两种参数形式：
#   <kernelsu-repo>/        -> KSU_KERNEL = <arg>/kernel
#   <kernelsu-repo>/kernel/ -> KSU_KERNEL = <arg>
# ---------------------------------------------------------------------------
if len(sys.argv) > 1:
    _arg = Path(sys.argv[1])
    if (_arg / "core" / "init.c").exists():
        KSU_KERNEL = _arg
    elif (_arg / "kernel" / "core" / "init.c").exists():
        KSU_KERNEL = _arg / "kernel"
    else:
        # 递归搜索 kernel/core/init.c（适应上游目录结构变化）
        found = False
        for p in _arg.rglob("kernel/core/init.c"):
            KSU_KERNEL = p.parent.parent
            found = True
            break
        if not found:
            KSU_KERNEL = _arg / "kernel"
else:
    KSU_KERNEL = Path("KernelSU/kernel")
    # 如果默认路径不存在，尝试递归搜索
    if not KSU_KERNEL.exists():
        for p in Path(".").rglob("kernel/core/init.c"):
            KSU_KERNEL = p.parent.parent
            break

# ---------------------------------------------------------------------------
# 小工具：按“语义行”匹配，忽略缩进与尾随空格/分号前后空格
# ---------------------------------------------------------------------------

def _norm(line: str) -> str:
    """归一化一行：去首尾空白，统一分号周围空格，用于比较代码语句是否相同。"""
    return " ".join(line.strip().split())


def _strip_paren_space(norm: str) -> str:
    """把 'foo ();' 归一为 'foo();'，兼容上游偶尔在括号前加空格的写法。"""
    return norm.replace(" (", "(").replace(") ", ")")


def _line_matches(line: str, target: str) -> bool:
    """判断一行代码（忽略缩进）是否等于目标语句。"""
    n = _strip_paren_space(_norm(line))
    t = _strip_paren_space(_norm(target))
    return n == t


def _indent(line: str) -> str:
    """提取行首缩进。"""
    return line[: len(line) - len(line.lstrip())]


# ---------------------------------------------------------------------------
# Kconfig：插入 KSU_SUSFS 菜单，并移除与 SUSFS 冲突的选项
# ---------------------------------------------------------------------------

def _find_endmenu_idx(lines: list[str]) -> int:
    """在 Kconfig 行中找到最外层 endmenu 的索引；找不到返回 -1。"""
    for i, line in enumerate(lines):
        if _norm(line) == "endmenu":
            return i
    return -1


_SUSFS_MENU = [
    'menu "KernelSU - SUSFS"',
    'config KSU_SUSFS',
    '\tbool "KernelSU addon - SUSFS"',
    '\tdepends on KSU',
    '\tdepends on THREAD_INFO_IN_TASK',
    '\tdefault y',
    '\thelp',
    '\t  Patch and Enable SUSFS to kernel with KernelSU.',
    '',
    'config KSU_SUSFS_SUS_PATH',
    '\tbool "Enable to hide suspicious path"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Allow hiding the user-defined path and all its sub-paths from various system calls.',
    '\t  - Use "add_sus_path_loop" instead of "add_sus_path" if the user-defined path is frequently modified.',
    '\t  - Use with cautious as it may cause performance loss and will be vulnerable to side channel attacks,',
    '\t    just disable this feature if it doesn\'t work for you or you don\'t need it at all.',
    '\t  - Effective only on zygote/zygote_next spawned user app process that is marked with TIF_PROC_UMOUNTED.',
    '',
    'config KSU_SUSFS_SUS_MOUNT',
    '\tbool "Enable to hide suspicious mounts"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Automatically assign fake mnt_id and fake mnt_group_id for mounts mounted by ksu process until',
    '\t    /sdcard is decrypted, this is to evade from mnt_id/mnt_group_id gap detections.',
    '\t  - Allow hiding all sus mounts from /proc/self/[mounts|mountinfo|mountstat] for non-su processes.',
    '\t  - Effective only on zygote/zygote_next spawned user app process that is marked with TIF_PROC_UMOUNTED.',
    '',
    'config KSU_SUSFS_SUS_KSTAT',
    '\tbool "Enable to spoof suspicious kstat"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Allow spoofing the kstat of user-defined file/directory.',
    '\t  - Effective on all processes with (uid % 100000) >= 10000.',
    '',
    'config KSU_SUSFS_SPOOF_UNAME',
    '\tbool "Enable to spoof uname"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Allow spoofing the string returned by uname syscall to user-defined string.',
    '\t  - Effective on all processes.',
    '',
    'config KSU_SUSFS_ENABLE_LOG',
    '\tbool "Enable logging susfs log to kernel"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Allow logging susfs log to kernel, uncheck it to completely disable all susfs log.',
    '',
    'config KSU_SUSFS_HIDE_KSU_SUSFS_SYMBOLS',
    '\tbool "Enable to hide ksu and susfs symbols from /proc/kallsyms"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Remove ksu and susfs symbols during compile time so it will be hidden from \'/proc/kallsyms\'.',
    '\t  - Effective on all processes.',
    '',
    'config KSU_SUSFS_SPOOF_CMDLINE_OR_BOOTCONFIG',
    '\tbool "Enable to spoof /proc/bootconfig (gki) or /proc/cmdline (non-gki)"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Spoof the output of /proc/bootconfig (gki) or /proc/cmdline (non-gki) with a user-defined file.',
    '\t  - Effective on all processes.',
    '',
    'config KSU_SUSFS_OPEN_REDIRECT',
    '\tbool "Enable to redirect a path to be opened with another path"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Allow redirecting a target path to be opened with another user-defined path.',
    '\t  - Both target path and redirected path must be existed before they can be added to the kernel.',
    '\t  - Users have to take care of the selinux permission of both target path and redirected path by themselves.',
    '\t  - OPEN_REDIRECT does not bypass some detections by default, but users can work with SUS_KSTAT to bypass them.',
    '\t  - Effective only on processes with pre-defined uid scheme.',
    '',
    'config KSU_SUSFS_SUS_MAP',
    '\tbool "Enable to hide some mmapped real file from different proc maps interfaces"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Allow hiding mmapped real file from /proc/<pid>/[maps|smaps|smaps_rollup|map_files|mem|pagemap].',
    '\t  - It does NOT support hiding for anon memory.',
    '\t  - It does NOT hide any inline hooks or plt hooks cause by the injected library itself.',
    '\t  - It may not be able to evade detections by apps that implement a good injection detection.',
    '\t  - Effective only on zygote/zygote_next spawned user app process that is marked with TIF_PROC_UMOUNTED',
    '\t    and with (uid % 100000) >= 10000.',
    '',
    'config KSU_SUSFS_PRIORITY_UID_FILTER',
    '\tbool "Enable to allow adding user-defined uids that will be hidden from getpriority/setpriority/ioprio_get/ioprio_set syscall"',
    '\tdepends on KSU_SUSFS',
    '\tdefault y',
    '\thelp',
    '\t  - Allow hiding user-defined uids from syscalls like getpriority/setpriority/ioprio_get/ioprio_set.',
    '\t  - Effective on all processes with uid >= 10000.',
    'endmenu',
]


def _remove_config_block(lines: list[str], config_name: str) -> tuple[list[str], bool]:
    """删除以 config <config_name> 开头的整个 config 块，直到下一个顶层 config 行或文件末尾。
    
    返回（新行列表，是否变更）。
    """
    new_lines = []
    skip = False
    changed = False
    for line in lines:
        n = _norm(line)
        if n.startswith(f"config {config_name}"):
            skip = True
            changed = True
            continue
        if skip:
            # 下一个顶层 config 行结束块
            if n.startswith("config ") and not n.startswith("config " + config_name):
                skip = False
                new_lines.append(line)
            # 空行或注释行在块内也跳过，直到下一个 config
            continue
        new_lines.append(line)
    return new_lines, changed


def modify_kconfig():
    """在 Kconfig 中添加完整的 KSU_SUSFS 菜单，并移除与 SUSFS 冲突的选项。

    优先在最外层 endmenu 前插入；若找不到 endmenu（上游 Kconfig 结构变动），
    则尝试在 menu "KernelSU" 内插入；最后回退到文件末尾追加，保证对上游
    结构漂移具备鲁棒性。
    """
    kconfig = KSU_KERNEL / "Kconfig"
    if not kconfig.exists():
        print(f"WARNING: {kconfig} not found, skipping SUSFS menu for KernelSU", file=sys.stderr)
        return False
    s = kconfig.read_text(encoding="utf-8")
    if "config KSU_SUSFS" in s:
        print("Kconfig: SUSFS menu already present")
    else:
        lines = s.split("\n")
        idx = _find_endmenu_idx(lines)
        if idx < 0:
            # 回退：找 menu "KernelSU"，在其 endmenu 前插入
            for i, line in enumerate(lines):
                if _norm(line) == 'menu "KernelSU"':
                    # 向后找该 menu 的 endmenu
                    depth = 0
                    j = i
                    while j < len(lines):
                        nj = _norm(lines[j])
                        if nj.startswith('menu "'):
                            depth += 1
                        elif nj == "endmenu":
                            depth -= 1
                            if depth == 0:
                                insert_lines = list(_SUSFS_MENU) + [""]
                                lines[j:j] = insert_lines
                                kconfig.write_text("\n".join(lines), encoding="utf-8")
                                print("Kconfig: SUSFS menu added inside menu \"KernelSU\"")
                                break
                    j += 1
                else:
                    continue
                break
            else:
                # 最后回退：追加到文件末尾
                lines.extend(["", *list(_SUSFS_MENU), ""])
                kconfig.write_text("\n".join(lines), encoding="utf-8")
                print("Kconfig: SUSFS menu appended to file end")
        else:
            # 在 endmenu 之前插入 SUSFS 子菜单（嵌套于 menu "KernelSU" 内）
            insert_lines = list(_SUSFS_MENU) + [""]
            lines[idx:idx] = insert_lines
            kconfig.write_text("\n".join(lines), encoding="utf-8")
            print("Kconfig: SUSFS menu added with all config options")

    # 移除 config KSU 的 depends on KPROBES && EXT4_FS（与 SUSFS 冲突）。
    # 该行可能不在 config KSU 紧随其后（中间可能有 tristate/default/help 等），
    # 所以需要跟踪是否在 config KSU 块内，并在整个块中搜索匹配。
    kconfig_changed = False
    lines = kconfig.read_text(encoding="utf-8").split("\n")
    new_lines = []
    in_ksu_config = False
    for line in lines:
        n = _norm(line)
        if n.startswith("config KSU") and not n.startswith("config KSU_"):
            in_ksu_config = True
            new_lines.append(line)
            continue
        if in_ksu_config:
            # 配置块结束：遇到下一个顶层 config / menu / choice / endmenu
            if n.startswith("config ") or n.startswith("menu ") or n.startswith("choice") or n == "endmenu" or n.startswith("endchoice"):
                in_ksu_config = False
            elif n.startswith("depends on KPROBES"):
                kconfig_changed = True
                print("Kconfig: removed depends on KPROBES from config KSU")
                continue
        new_lines.append(line)
    kconfig.write_text("\n".join(new_lines), encoding="utf-8")

    # 移除 config KSU_X86_PATCH_SYSCALL_DISPATCHER 整个块
    s = kconfig.read_text(encoding="utf-8")
    lines = s.split("\n")
    new_lines, removed = _remove_config_block(lines, "KSU_X86_PATCH_SYSCALL_DISPATCHER")
    if removed:
        kconfig.write_text("\n".join(new_lines), encoding="utf-8")
        print("Kconfig: removed config KSU_X86_PATCH_SYSCALL_DISPATCHER block")
        kconfig_changed = True

    if kconfig_changed:
        print("Kconfig: conflicting options removed")
    return True


# ---------------------------------------------------------------------------
# init.c：添加 SUSFS 支持
# ---------------------------------------------------------------------------

def _add_susfs_include(s: str):
    """在 init.c 中加入 #include <linux/susfs.h>，尝试多个可能的调度头文件锚点。"""
    markers = [
        "#include <linux/sched.h>",
        "#include <linux/sched/task.h>",
        "#include <linux/sched/signal.h>",
        "#include <linux/sched/wake_q.h>",
        "#include <linux/sched/cputime.h>",
    ]
    if "#include <linux/susfs.h>" in s:
        return s, True, "include already present"

    for marker in markers:
        if marker in s:
            s = s.replace(marker, marker + "\n#include <linux/susfs.h>", 1)
            return s, True, f"added after {marker}"

    # 回退：任何 #include <linux/*.h> 行之后插入
    import re
    m = re.search(r"#include <linux/[^>]+\.h>\n", s)
    if m:
        end = m.end()
        s = s[:end] + "#include <linux/susfs.h>\n" + s[end:]
        return s, True, "added after first linux include"

    return s, False, "no suitable include anchor found"


def _remove_init_c_blocks(s: str):
    """移除 init.c 中与 SUSFS 冲突的 x86_guard / ksu_late_loaded / ksu_bundled 块。

    与 upstream 10_enable_susfs_for_ksu.patch 保持一致：
    - 移除 #if defined(__x86_64__) && !defined(CONFIG_KSU_X86_PATCH_SYSCALL_DISPATCHER)
      块（含 asm/cpufeature.h, linux/version.h 引用和 X86_FEATURE_INDIRECT_SAFE 检查）
    - 移除 bool ksu_late_loaded; 及其赋值逻辑
    - 移除 #ifdef MODULE ... ksu_bundled ... #endif 块
    """
    changed = False

    # 步骤1：移除 x86_guard 块
    x86_guard_start = "#if defined(__x86_64__) && !defined(CONFIG_KSU_X86_PATCH_SYSCALL_DISPATCHER)"
    x86_guard_end = "#endif"
    lines = s.split("\n")
    new_lines = []
    skip_depth = 0
    removed = False
    for line in lines:
        n = _norm(line)
        if n == x86_guard_start:
            skip_depth = 1
            removed = True
            changed = True
            print("init.c: removed x86_guard block (#if defined(__x86_64__) ...)")
            continue
        if skip_depth > 0:
            if n == x86_guard_end:
                skip_depth -= 1
            continue
        new_lines.append(line)
    s = "\n".join(new_lines)

    # 步骤2：移除 x86_guard 模块参数检查块（在 kernelsu_init() 内部）
    # 匹配：#if defined(__x86_64__) && !defined(CONFIG_KSU_X86_PATCH_SYSCALL_DISPATCHER)
    #       ... (多行 pr_alert)
    #       #endif
    lines = s.split("\n")
    new_lines = []
    skip_depth = 0
    for line in lines:
        n = _norm(line)
        if n.startswith("#if defined(__x86_64__)") and "X86_PATCH_SYSCALL_DISPATCHER" in n:
            skip_depth = 1
            removed = True
            changed = True
            continue
        if skip_depth > 0:
            if n == "#endif":
                skip_depth -= 1
            continue
        new_lines.append(line)
    s = "\n".join(new_lines)

    # 步骤3：移除 ksu_late_loaded 声明（任意位置，任意缩进）
    lines = s.split("\n")
    new_lines = []
    for line in lines:
        n = _norm(line)
        if n == "bool ksu_late_loaded;" or n.startswith("bool ksu_late_loaded"):
            removed = True
            changed = True
            print("init.c: removed bool ksu_late_loaded;")
            continue
        new_lines.append(line)
    s = "\n".join(new_lines)

    # 步骤4：移除 ksu_late_loaded 条件块（if (ksu_late_loaded) / if (!ksu_late_loaded)）。
    # 由于 ksu_late_loaded 变量已不存在，这些 if 块必须整体移除，否则会导致
    # 编译错误（使用未声明的变量）。按花括号计数匹配完整的 if(...) { ... } 块。
    lines = s.split("\n")
    new_lines = []
    i = 0
    while i < len(lines):
        line = lines[i]
        n = _norm(line)
        if n.startswith("if (ksu_late_loaded) {") or n.startswith("if (!ksu_late_loaded) {"):
            # 匹配完整的 if(...) { ... } 块
            brace_depth = 1
            j = i + 1
            while j < len(lines) and brace_depth > 0:
                for ch in lines[j]:
                    if ch == "{":
                        brace_depth += 1
                    elif ch == "}":
                        brace_depth -= 1
                j += 1
            if brace_depth == 0:
                changed = True
                print(f"init.c: removed ksu_late_loaded conditional block at line {i+1}")
                i = j  # skip past the closing brace
                continue
        new_lines.append(line)
        i += 1
    s = "\n".join(new_lines)

    # 步骤4b：移除 ksu_late_loaded 赋值行（在 #ifdef MODULE 块中，变量已不存在）
    lines = s.split("\n")
    new_lines = []
    for line in lines:
        n = _norm(line)
        if "ksu_late_loaded =" in n:
            removed = True
            changed = True
            print("init.c: removed ksu_late_loaded assignment line")
            continue
        new_lines.append(line)
    s = "\n".join(new_lines)

    # 步骤5：移除 ksu_bundled 模块参数块（任意位置，任意缩进）。
    # 只移除包含 ksu_bundled 的行；残留的 #ifdef MODULE / #endif 是合法的空块，
    # 不会导致编译错误。
    lines = s.split("\n")
    new_lines = []
    for line in lines:
        n = _norm(line)
        if "ksu_bundled" in n:
            removed = True
            changed = True
            print("init.c: removed ksu_bundled line")
            continue
        new_lines.append(line)
    s = "\n".join(new_lines)

    # 步骤6：移除 init() 内的 x86_guard 模块检查块（pr_alert 系列 + return -ENOSYS）
    lines = s.split("\n")
    new_lines = []
    skip_depth = 0
    for line in lines:
        n = _norm(line)
        if n.startswith("#if defined(__x86_64__)") and "X86_PATCH_SYSCALL_DISPATCHER" in n:
            skip_depth = 1
            removed = True
            changed = True
            continue
        if skip_depth > 0:
            if n == "#endif":
                skip_depth -= 1
            continue
        new_lines.append(line)
    s = "\n".join(new_lines)

    return s, changed


def _replace_hook_inits(s: str):
    """把 hook 初始化调用替换为受 CONFIG_KSU_SUSFS 保护的 susfs_init()。

    只插入一次 susfs_init()：第一个命中的 hook 调用被替换为 susfs_init()，
    其余的 hook 调用直接移除（避免重复调用 susfs_init()）。若文件中已存在
    susfs_init()（例如前置补丁已处理过），则直接移除所有 hook 调用，
    不再插入额外的 susfs_init()。
    """
    # 常见的 hook 初始化调用；上游 KernelSU 可能改名，这里多备几个候选。
    # 只要命中任意一个，就把第一个替换为 susfs_init()，其余移除。
    hook_calls = (
        "ksu_syscall_hook_manager_init();",
        "ksu_syscall_hook_init();",
        "ksu_lsm_hook_init();",
        "ksu_syscall_table_hook_init();",
        "ksu_hooks_init();",
        "ksu_hook_manager_init();",
        "ksu_lsm_init();",
    )
    already_has_susfs = "susfs_init()" in s
    susfs_added = False
    changed = False
    lines = s.split("\n")
    new_lines = []
    for line in lines:
        n = _strip_paren_space(_norm(line))
        matched = None
        for hc in hook_calls:
            if n == _strip_paren_space(_norm(hc)):
                matched = hc
                break
        if matched is None:
            new_lines.append(line)
            continue
        changed = True
        if already_has_susfs or susfs_added:
            # 移除重复的 hook 调用，不再插入额外的 susfs_init()
            continue
        indent = _indent(line)
        new_lines.append(f"{indent}#if defined(CONFIG_KSU_SUSFS)")
        new_lines.append(f"{indent}    susfs_init();")
        new_lines.append(f"{indent}#endif")
        susfs_added = True
    return "\n".join(new_lines), changed


def _insert_susfs_init_in_func(s: str):
    """若 susfs_init() 仍未出现，在 kernelsu_init() 函数体末尾（return 0; 前）插入。"""
    if "susfs_init()" in s:
        return s, False, "susfs_init() already present"

    func_patterns = (
        "kernelsu_init(",
        "ksu_init(",
        "init_kernelsu(",
        "ksu_module_init(",
        "kernelsu_module_init(",
        "ksu_driver_init(",
    )
    for fp in func_patterns:
        idx = s.find(fp)
        if idx < 0:
            continue
        ret_idx = s.find("return 0;", idx)
        if ret_idx < 0:
            continue
        insertion = (
            "\n    #ifdef CONFIG_KSU_SUSFS\n"
            "    susfs_init();\n"
            "    #endif\n"
        )
        s = s[:ret_idx] + insertion + s[ret_idx:]
        return s, True, f"inserted susfs_init() before return 0; in {fp}"

    return s, False, "kernelsu_init() function not found"


def _guard_removed_hook_calls(s: str):
    """守卫已从 Kbuild 移除的 hook 清理函数，仅在未启用 SUSFS 时调用。

    这些函数的 .o 已被 modify_kbuild() 移出编译，若 SUSFS 启用则不应再调用，
    否则会造成 undefined symbol 链接错误。
    """
    # 常见的已从 Kbuild 移除的 hook 清理调用；上游可能改名，多备候选。
    guarded_calls = (
        "ksu_lsm_hook_init();",
        "ksu_syscall_hook_manager_exit();",
        "ksu_lsm_hook_exit();",
        "ksu_syscall_hook_exit();",
        "ksu_hook_manager_exit();",
        "ksu_lsm_exit();",
    )
    changed = False
    lines = s.split("\n")
    new_lines = []

    for line in lines:
        n = _strip_paren_space(_norm(line))
        match = None
        for gc in guarded_calls:
            if n == _strip_paren_space(_norm(gc)):
                match = gc
                break

        if match is None:
            new_lines.append(line)
            continue

        # 如果上一行已经是对应的 #ifndef CONFIG_KSU_SUSFS，说明已守卫，跳过
        if new_lines and _norm(new_lines[-1]) == "#ifndef CONFIG_KSU_SUSFS":
            new_lines.append(line)
            continue

        indent = _indent(line)
        new_lines.append(f"{indent}#ifndef CONFIG_KSU_SUSFS")
        new_lines.append(line)
        new_lines.append(f"{indent}#endif")
        changed = True

    return "\n".join(new_lines), changed


def modify_init_c():
    """在 init.c 中添加 SUSFS 支持。"""
    init_c = KSU_KERNEL / "core" / "init.c"
    if not init_c.exists():
        print(f"ERROR: {init_c} not found, cannot integrate SUSFS for KernelSU", file=sys.stderr)
        return False
    s = init_c.read_text(encoding="utf-8")
    changed = False

    # 步骤1：移除与 SUSFS 冲突的代码块（x86_guard, ksu_late_loaded, ksu_bundled）
    s, block_changed = _remove_init_c_blocks(s)
    if block_changed:
        changed = True

    # 步骤2：添加 #include <linux/susfs.h>
    s, inc_ok, inc_msg = _add_susfs_include(s)
    if inc_ok:
        changed = True
        print(f"init.c: {inc_msg}")
    else:
        print(f"WARNING: {inc_msg}", file=sys.stderr)

    # 步骤3：把 hook 初始化替换为受 CONFIG_KSU_SUSFS 保护的 susfs_init()
    s, hook_ok = _replace_hook_inits(s)
    if hook_ok:
        changed = True
        print("init.c: replaced hook init calls with susfs_init()")

    # 步骤4：若仍未出现 susfs_init()，在 kernelsu_init() 内插入
    s, ins_ok, ins_msg = _insert_susfs_init_in_func(s)
    if ins_ok:
        changed = True
        print(f"init.c: {ins_msg}")
    else:
        print(f"init.c: {ins_msg}")

    # 步骤5：守卫已从 Kbuild 移除的 hook 清理函数
    s, guard_ok = _guard_removed_hook_calls(s)
    if guard_ok:
        changed = True
        print("init.c: guarded removed-hook cleanup calls with #ifndef CONFIG_KSU_SUSFS")

    if changed:
        init_c.write_text(s, encoding="utf-8")
        print("init.c: SUSFS support added")
        return True
    elif "susfs_init()" in s and "#include <linux/susfs.h>" in s:
        print("init.c: SUSFS support already present")
        return True
    else:
        print("init.c: SUSFS support could not be added", file=sys.stderr)
        return False


# ---------------------------------------------------------------------------
# Kbuild：移除旧 hook 编译单元及 KSU_X86_PATCH_SYSCALL_DISPATCHER 块
# ---------------------------------------------------------------------------

_HOOK_OBJS = (
    "kernelsu-objs += hook/lsm_hook.o",
    # setuid_hook.o 保留：su/resuid 逻辑与 SUSFS 替换的 hook 机制无关，
    # 与 upstream 10_enable_susfs_for_ksu.patch 保持一致。
    "kernelsu-objs += hook/syscall_event_bridge.o",
    "kernelsu-objs += hook/syscall_hook_manager.o",
    "kernelsu-objs += hook/tp_marker.o",
    "kernelsu-objs += hook/arm64/patch_memory.o",
    "kernelsu-objs += hook/arm64/syscall_hook.o",
    "kernelsu-objs += hook/x86_64/patch_memory.o",
    "kernelsu-objs += hook/x86_64/syscall_hook.o",
    "kernelsu-objs += hook/riscv64/patch_memory.o",
    "kernelsu-objs += hook/riscv64/syscall_hook.o",
)


def modify_kbuild():
    """在 Kbuild 中移除与 SUSFS 冲突的 hook 编译单元。

    与 upstream 10_enable_susfs_for_ksu.patch 保持一致：移除所有与 SUSFS
    冲突的 hook 编译单元，包括顶层和 ifeq 块内的 arch-specific 行，
    以及 KSU_X86_PATCH_SYSCALL_DISPATCHER ccflags 块。

    使用模式匹配而非精确行匹配，以适应上游 KernelSU 的命名和结构变化。
    """
    kbuild = KSU_KERNEL / "Kbuild"
    if not kbuild.exists():
        print(f"WARNING: {kbuild} not found, skipping Kbuild cleanup", file=sys.stderr)
        return True
    s = kbuild.read_text(encoding="utf-8")
    changed = False

    # 移除 hook 编译单元：匹配任何 kernelsu-objs += hook/... 行
    # 保留 setuid_hook.o（su/resuid 逻辑与 SUSFS 替换的 hook 机制无关）
    hook_patterns = [
        "hook/lsm_hook.o",
        "hook/syscall_event_bridge.o",
        "hook/syscall_hook_manager.o",
        "hook/tp_marker.o",
        "hook/arm64/patch_memory.o",
        "hook/arm64/syscall_hook.o",
        "hook/x86_64/patch_memory.o",
        "hook/x86_64/syscall_hook.o",
        "hook/riscv64/patch_memory.o",
        "hook/riscv64/syscall_hook.o",
    ]
    lines = s.split("\n")
    new_lines = []
    for line in lines:
        n = _norm(line)
        is_hook_obj = n.startswith("kernelsu-objs +=") and "hook/" in n
        is_setuid = "setuid_hook.o" in n
        if is_hook_obj and not is_setuid:
            changed = True
            continue  # 移除该行
        new_lines.append(line)
    s = "\n".join(new_lines)

    # 移除 KSU_X86_PATCH_SYSCALL_DISPATCHER ccflags 块
    # 上游补丁中的行带有前导 '-'（表示删除），但在实际源码中没有 '-'
    x86_block_start = "ifeq ($(CONFIG_KSU_X86_PATCH_SYSCALL_DISPATCHER),y)"
    x86_block_mid = "ccflags-y += -DCONFIG_KSU_X86_PATCH_SYSCALL_DISPATCHER=1"
    x86_block_end = "endif"
    lines = s.split("\n")
    new_lines = []
    skip_depth = 0
    for line in lines:
        n = _norm(line)
        if n == x86_block_start:
            skip_depth = 1
            changed = True
            print("Kbuild: removed KSU_X86_PATCH_SYSCALL_DISPATCHER block")
            continue
        if skip_depth > 0:
            if n == x86_block_end:
                skip_depth -= 1
            continue
        new_lines.append(line)
    s = "\n".join(new_lines)

    if changed:
        kbuild.write_text(s, encoding="utf-8")
        print("Kbuild: old hook objects and KSU_X86_PATCH_SYSCALL_DISPATCHER removed")
    else:
        print("Kbuild: no old hook objects found")
    return True


# ---------------------------------------------------------------------------
# Makefile：添加 SUSFS_VERSION 信息块
# ---------------------------------------------------------------------------

def modify_makefile():
    """在 Makefile 中添加 SUSFS 版本信息块。

    与 upstream 10_enable_susfs_for_ksu.patch 保持一致：
    在 format target 之后添加 SUSFS_VERSION 检测块。
    """
    makefile = KSU_KERNEL / "Makefile"
    if not makefile.exists():
        print(f"WARNING: {makefile} not found, skipping Makefile SUSFS block", file=sys.stderr)
        return True
    s = makefile.read_text(encoding="utf-8")
    if "SUSFS_VERSION" in s:
        print("Makefile: SUSFS_VERSION block already present")
        return True

    susfs_block = """

## For susfs stuff ##
ifeq ($(shell test -e $(srctree)/fs/susfs.c; echo $$?),0)
$(eval SUSFS_VERSION=$(shell cat $(srctree)/include/linux/susfs.h | grep -E '^#define SUSFS_VERSION' | cut -d' ' -f3 | sed 's/\"//g'))
$(info )
$(info -- SUSFS_VERSION: $(SUSFS_VERSION))
else
$(info -- You have not integrated susfs in your kernel yet.)
$(info -- Read: https://gitlab.com/simonpunk/susfs4ksu)
endif

"""
    anchor = "check-format:\n\t$(FORMAT_FILES) | xargs -0 clang-format --dry-run --Werror\n"
    if anchor in s:
        s = s.replace(anchor, anchor + susfs_block, 1)
    else:
        # 回退：追加到文件末尾
        s = s.rstrip("\n") + susfs_block

    makefile.write_text(s, encoding="utf-8")
    print("Makefile: SUSFS_VERSION block added")
    return True


# ---------------------------------------------------------------------------
# ksud.h / ksud_integration.c：移除 ksu_stop_input_hook_runtime
#
# upstream 10_enable_susfs_for_ksu.patch 删除了 ksu_stop_input_hook_runtime 的
# 声明（ksud.h）与所有调用（ksud_integration.c），改用 static_key 逻辑。但该
# 补丁针对较旧的 tiann/KernelSU 提交，在较新提交中上下文易漂移，patch 命令
# 会部分失败：声明被删而调用残留，导致 -Werror 隐式声明编译错误。
# 本函数用宽松匹配移除残留调用，并清理 ksud.h 的声明，
# 保证无论 patch 部分应用到何种程度，编译都不会因该函数失败。
# ---------------------------------------------------------------------------

def _remove_lines_containing(path: Path, marker: str) -> bool:
    """删除文件中所有包含 marker 的行，返回是否有变更。"""
    if not path.exists():
        print(f"WARNING: {path} not found, skipping", file=sys.stderr)
        return False
    lines = path.read_text(encoding="utf-8").split("\n")
    new_lines = [ln for ln in lines if marker not in ln]
    if len(new_lines) != len(lines):
        path.write_text("\n".join(new_lines), encoding="utf-8")
        return True
    return False


def modify_ksud() -> bool:
    """在 ksud_integration.c / ksud.h / boot_event.c 中移除 ksu_stop_input_hook_runtime。

    upstream 10_enable_susfs_for_ksu.patch 删除了该函数的声明（ksud.h）与所有
    调用（ksud_integration.c），改用 static_key 逻辑。但该补丁针对较旧的
    tiann/KernelSU 提交，在较新提交中上下文易漂移，patch 命令会部分失败：
    声明被删而调用残留，导致 -Werror 隐式声明编译错误。

    本函数用逐行宽松匹配把残留调用移除，并清理 ksud.h 的声明，保证无论 patch
    部分应用到何种程度，编译都不会因该函数失败。对上游 KernelSU 提交漂移和
    函数名可能的微小变化提供多候选回退。

    返回 True 表示：无残留（已干净）或已成功清理；返回 False 表示：发现残留但
    未能清理（不应发生，仅作防御）。
    """
    found_any = False  # 是否在任一文件中发现过 ksu_stop_input_hook_runtime
    removed_any = False  # 是否成功移除了至少一处

    # 需要清理的文件列表：上游 KernelSU 可能将 ksu_stop_input_hook_runtime 放在
    # ksud_integration.c / boot_event.c，也可能放在其他 .c 文件中。
    ksud_files = [
        KSU_KERNEL / "runtime" / "ksud_integration.c",
        KSU_KERNEL / "runtime" / "boot_event.c",
    ]
    # 扫描所有 .c 文件以捕获上游可能移动到其他文件的情况
    try:
        for p in KSU_KERNEL.rglob("*.c"):
            if p not in ksud_files:
                ksud_files.append(p)
    except Exception:
        pass
    ksud_h = KSU_KERNEL / "runtime" / "ksud.h"
    if not ksud_h.exists():
        # 递归搜索 ksud.h
        for p in KSU_KERNEL.rglob("ksud.h"):
            ksud_h = p
            break

    # 各 .c 文件：移除所有对 ksu_stop_input_hook_runtime 的调用/定义。
    markers = [
        "ksu_stop_input_hook_runtime()",
        "ksu_stop_input_hook_runtime",
    ]
    for ksud_file in ksud_files:
        if not ksud_file.exists():
            continue
        lines_before = ksud_file.read_text(encoding="utf-8")
        file_changed = False
        for marker in markers:
            if marker in lines_before:
                found_any = True
            if _remove_lines_containing(ksud_file, marker):
                removed_any = True
                file_changed = True
                print(f"{ksud_file.name}: 移除 {marker}")
        if not file_changed:
            print(f"{ksud_file.name}: 未发现 ksu_stop_input_hook_runtime 残留，无需处理")

    # ksud.h：移除已不存在的函数声明，避免编译器把残留调用当隐式声明
    if ksud_h.exists():
        h_markers = ["void ksu_stop_input_hook_runtime(void);", "ksu_stop_input_hook_runtime(void);"]
        h_lines_before = ksud_h.read_text(encoding="utf-8")
        h_changed = False
        for marker in h_markers:
            if marker in h_lines_before:
                found_any = True
            if _remove_lines_containing(ksud_h, marker):
                h_changed = True
                removed_any = True
                print(f"ksud.h: 移除声明 {marker}")
        if not h_changed:
            print("ksud.h: ksu_stop_input_hook_runtime 声明已不存在，无需处理")

    # 决策逻辑：
    # - 未在任何文件中发现：已经是干净状态，返回 True
    # - 发现了且成功移除了：返回 True
    # - 发现了但未能移除：不应发生，返回 False（防御性）
    if not found_any:
        return True
    if removed_any:
        return True
    return False


def main():
    kconfig_ok = modify_kconfig()
    init_ok = modify_init_c()
    kbuild_ok = modify_kbuild()
    makefile_ok = modify_makefile()
    ksud_ok = modify_ksud()

    # init.c 是关键：没有 susfs_init() 就没有 SUSFS，其余步骤为 best-effort
    if not init_ok:
        print("ERROR: 无法在 KernelSU init.c 中集成 SUSFS，构建将中断", file=sys.stderr)
        sys.exit(1)

    # 非关键步骤失败只打印警告，不阻断构建，保证对上游 KernelSU 频繁变动的鲁棒性
    if not kconfig_ok:
        print("WARNING: Kconfig 集成失败，SUSFS 菜单可能缺失，但不影响编译", file=sys.stderr)
    if not kbuild_ok:
        print("WARNING: Kbuild 清理失败，旧 hook 编译单元可能残留，可能引发链接冲突", file=sys.stderr)
    if not makefile_ok:
        print("WARNING: Makefile SUSFS_VERSION 块添加失败，不影响编译", file=sys.stderr)
    if not ksud_ok:
        print("WARNING: ksud_integration.c/ksud.h 清理失败，可能残留 ksu_stop_input_hook_runtime", file=sys.stderr)

    print("apply_kernelsu_susfs.py: 集成完成（关键步骤 init.c 已通过）")
    sys.exit(0)


if __name__ == "__main__":
    main()
