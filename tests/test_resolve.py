import json, os, pathlib, sys
sys.path.insert(0, os.environ.get('HCG_SRC_DIR', str(pathlib.Path(__file__).resolve().parent.parent / 'src')))
import media_server as m

cases = ['龙猫', '两京十五日', '两京十五日 第三集', '两京十五日 第二季', '龙猫 第二集',
         '罗小黑战记', '罗小黑战记 第1季', '罗小黑战记 第2集', '海绵宝宝：皮老板大电影', '不存在的片子xyz']
for q in cases:
    try:
        r = m.resolve_voice_query(q)
        print('OK ', q, '=>', r['itemId'], r['type'], r['display'], 'start=%s' % r['start'])
    except m.VoiceCastError as e:
        print('ERR', q, '=>', e.status, e.code, str(e))
    except Exception as e:
        print('EXC', q, '=>', type(e).__name__, e)
print('parse:', m.parse_media_query('两京十五日 第三集'), m.parse_media_query('罗小黑战记 第二季 第二集'))
