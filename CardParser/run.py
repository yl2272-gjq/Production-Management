# -*- coding: utf-8 -*-
"""CardParser CLI：流程卡 .xls/.pdf -> 流程卡草稿.json + 导入报告.md。

用法：
  python run.py 卡1.xls 卡2.xls [--db 排产库.db] [--out 输出目录]
  参数也可是目录：目录内 *.xls/*.pdf 全部按文件名排序参与解析。
  无需排产数据库；--db 仅保留旧调用参数，不参与解析。
"""
import argparse
import glob
import os
import sys
import logging
from logging.handlers import RotatingFileHandler
from errors import classify_error

from db import latest_backup
from pipeline import run_pipeline, write_outputs
from runtime_config import get_config, require_isolated_path, require_access_path, require_registry_path, require_output_directory

BACKUP_DIR = r"E:\AIProjects\CNC\PlanningPanel\排产数据备份"
CONFIG = get_config() if 'CNC_CONFIG' in os.environ else None
if CONFIG:
    BACKUP_DIR = CONFIG['backup_dir']


def collect_cards(args):
    """参数展开：目录 -> 内部 .xls/.pdf（按文件名排序）；文件原样保留。"""
    paths = []
    for a in args:
        if os.path.isdir(a):
            paths.extend(sorted(glob.glob(os.path.join(a, "*.xls"))))
            paths.extend(sorted(glob.glob(os.path.join(a, "*.pdf"))))
        else:
            paths.append(a)
    return paths


def _main(argv=None):
    ap = argparse.ArgumentParser(description="流程卡解析：生成流程卡草稿.json + 导入报告（最多100卡）")
    ap.add_argument("cards", nargs="*", help="流程卡 .xls/.pdf（或目录）")
    ap.add_argument('--registry',help='本地登记库路径，默认配置的data_dir/card_registry.db')
    modes=ap.add_mutually_exclusive_group()
    modes.add_argument('--confirm-batch',help='显式确认已检查通过的本地批次，不写共享目录')
    modes.add_argument('--publish',action='store_true',help='发布或重试累计已确认卡及五单位')
    modes.add_argument('--backup-registry',help='完整SQLite备份目标新文件，包含原件')
    modes.add_argument('--restore-registry',help='从完整包恢复，校验后切换并保留安全包')
    modes.add_argument('--restore-preview',help='只读核查完整恢复包，输出确认token')
    ap.add_argument('--token',help='恢复预览返回的token，确认恢复必须提供')
    ap.add_argument('--actor',default='本机操作员',help='本机操作人留痕标识')
    ap.add_argument("--db", default=None,
                    help="旧参数兼容；草稿解析不读取排产库")
    ap.add_argument("--out", default=CONFIG['output_dir'] if CONFIG else ".", help="输出目录")
    args = ap.parse_args(argv)
    if CONFIG is None:ap.error('CLI必须提供显式CNC_CONFIG；验收请使用隔离测试配置')
    if args.restore_registry and not args.token:ap.error('请先用 --restore-preview 核查范围，再以 --token 确认恢复')
    if args.token and not args.restore_registry:ap.error('--token 仅用于确认 --restore-registry')
    try:
        if args.registry:require_registry_path(args.registry,CONFIG)
        if args.backup_registry:require_access_path(args.backup_registry,CONFIG,'write')
        if args.restore_registry:require_access_path(args.restore_registry,CONFIG,'read')
        if args.restore_preview:require_access_path(args.restore_preview,CONFIG,'read')
        if args.cards:
            require_output_directory(args.out,CONFIG)
            for path in args.cards:require_access_path(path,CONFIG,'read')
    except ValueError as exc:ap.error(str(exc))
    if args.confirm_batch or args.publish or args.backup_registry or args.restore_registry or args.restore_preview:
        if args.cards: ap.error('确认或发布模式不能同时解析文件')
        from registry import Registry
        from publication import Publisher
        import json
        try:
            store=Registry(args.registry)
            if args.confirm_batch: result=store.confirm_batch(args.confirm_batch,args.actor)
            elif args.publish: result=Publisher(store).publish_catalog()
            else:
                from backup import RegistryBackup
                service=RegistryBackup(store)
                if args.backup_registry:result=service.backup_registry(args.backup_registry)
                elif args.restore_preview:result=service.preview_restore(args.restore_preview)
                else:result=service.restore_registry(args.restore_registry,expected_token=args.token,actor=args.actor)
            print(json.dumps(result,ensure_ascii=False,indent=2))
            if result.get('shared_state')=='failed': return 1
            return 0
        except Exception as exc:
            status,body=classify_error(exc)
            print(body['error'],file=sys.stderr);return 1
    if CONFIG:
        try:
            require_isolated_path(args.out, CONFIG)
            for p in args.cards:
                require_isolated_path(p, CONFIG)
            if args.db:
                require_isolated_path(args.db, CONFIG)
        except ValueError as e:
            sys.exit(str(e))

    cards = collect_cards(args.cards)
    try:
        for path in cards:require_access_path(path,CONFIG,'read')
    except ValueError as exc:ap.error(str(exc))
    missing = [p for p in cards if not os.path.exists(p)]
    if missing:
        sys.exit("文件不存在: " + ", ".join(missing))
    if not cards:
        sys.exit("未找到流程卡文件（目录内需有 .xls/.pdf）")

    from registry import Registry
    from ledger import Ledger
    from drafts import Drafts
    store=Registry(args.registry)
    original_sources=store.archive_inputs(cards)
    names={r['procedure_code']:{'name':r['name']} for r in Ledger(store).search()}
    result = run_pipeline(cards,ledger=names)
    result['original_sources']=original_sources
    result.update(Drafts(store).save_batch(result))
    json_path, md_path = write_outputs(result, args.out)
    counts=result['counts']
    print(f"流程卡 {counts['input_cards']} 张（{len(cards)} 个文件）；候选 {counts['candidate_cards']}；"
          f"待核查 {counts['quarantined_cards']}；重复跳过 {counts['duplicate_inputs']}；冲突 {counts['conflict_inputs']}")
    if result["card_errors"]:
        print(f"警告：{len(result['card_errors'])} 项解析失败或待核查问题，"
              "详见导入报告「可定位的解析失败与待核查」节")
    print(f"输出: {json_path}")
    print(f"输出: {md_path}")
    print(f"本地草稿批次: {result['batch_id']}；尚未确认或发布")
    if result['limit_exceeded']:
        sys.exit(result['errors'][0]['reason'])


def main(argv=None):
    if CONFIG:
        try:
            directory=os.path.join(CONFIG['data_dir'],'logs');os.makedirs(directory,exist_ok=True)
            logger=logging.getLogger('errors')
            if not logger.handlers:
                handler=RotatingFileHandler(os.path.join(directory,'cli-errors.log'),maxBytes=1024*1024,backupCount=3,encoding='utf-8')
                handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
                logger.addHandler(handler);logger.setLevel(logging.ERROR);logger.propagate=False
        except OSError:
            print('日志目录不可写；请检查CNC_CONFIG的data_dir权限和同名文件，未执行业务操作',file=sys.stderr)
            return 1
    try:return _main(argv)
    except Exception as exc:
        status,body=classify_error(exc)
        print(body['error'],file=sys.stderr);return 1


if __name__ == "__main__":
    sys.exit(main())

