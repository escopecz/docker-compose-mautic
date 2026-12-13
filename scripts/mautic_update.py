"""Manual updates for JSON Compose stacks. Run from Update Mautic on main.

Set SSH_PRIVATE_KEY and variables PHP_MAINT_HOST and PHP_MAINT_HOST_KEY.
Root-only /etc/mautic/update-sites.json contains database (MySQL container),
bootstrap (image, version, digest of matching official Apache release) and
sites, an array of [absolute JSON path, web container, DB name, hostname].
For stacks mounting the application root append cron container and volume key.
Keep /root/mautic-updates/RUN-ATTEMPT and old images/volumes for recovery.
After a failed migration, reconcile the database with original.json before
restarting services. Check update.log and the site's migration.log first.
"""
import gzip
import json
import os
import re
import shutil
import subprocess as sp
import sys
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = '/var/www/html'
INVENTORY = Path('/etc/mautic/update-sites.json')
EDITOR = 'docroot/plugins/GrapesJsBuilderBundle/Assets/library/js/dist/builder.js'
LABEL = 'org.mautic.update.source'


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def version(value):
    require(re.fullmatch(r'7\.(?:0|[1-9]\d{0,3})\.(?:0|[1-9]\d{0,3})', value), 'Expected stable 7.x.y')
    return tuple(map(int, value.split('.')))


def digest(value):
    require(re.fullmatch('sha256:[0-9a-f]{64}', value), 'Missing release digest')
    return value


def run(*args, data=None):
    return sp.check_output(args, text=True, input=data, stderr=sp.STDOUT).strip()


def inspect(name):
    return json.loads(run('docker', 'inspect', name))[0]


def cli(container, *args):
    return run('docker', 'exec', '-u', 'www-data', container, 'php', ROOT+'/bin/console', *args, '-n', '--no-ansi')


def live_version(container):
    value = cli(container, '--version').split('Mautic ')[-1].split()[0]
    version(value)
    return value


def pending(container):
    rows = cli(container, 'doctrine:migrations:list')
    return {line.split('|')[1].strip() for line in rows.splitlines() if 'not migrated' in line and '|' in line}


def verify(site, target):
    for name in site['names']:
        for _ in range(120):
            state = inspect(name)['State']
            if state['Running'] and state.get('Health', {}).get('Status', 'healthy') == 'healthy':
                break
            time.sleep(2)
        else:
            raise RuntimeError('Container health timeout')
        require(live_version(name) == target, 'Unexpected application version')
        cli(name, 'dbal:run-sql', 'SELECT 1')
        run('docker', 'exec', name, 'test', '-s', ROOT+'/'+EDITOR)
    if len(site['names']) > 1:
        require('cron' in run('docker','exec',site['names'][1],'ps','-eo','comm').split(), 'Missing cron')
    html = run('curl', '-fsS', '--max-time', '60', '--retry', '2', 'https://'+site['host']+'/s/login')
    require('password' in html.lower(), 'Login check failed')


def discover(inv, target):
    sites = []
    for index, row in enumerate(inv['sites'], 1):
        filename, web, db, host, *extra = row
        names = [web] + extra[:1]
        path = Path(filename)
        config = json.loads(path.read_bytes())
        info = inspect(web)
        labels = info['Config']['Labels']
        project = labels['com.docker.compose.project']
        image = info['Config']['Image']
        current = live_version(web)
        require(version(current) <= version(target), 'Downgrade refused')
        origin = inv['bootstrap']
        source = origin['digest'] if (image,current)==(origin['image'],origin['version']) else labels.get(LABEL,'')
        digest(source)
        services = []
        for name in names:
            item = inspect(name)
            service = item['Config']['Labels']['com.docker.compose.service']
            require(config['services'][service]['image']==image and item['Image']==info['Image'], 'Compose drift')
            services.append(service)
        dc = ['docker','compose','-p',project,'-f',str(path)]
        run(*dc,'config','--quiet')
        mounts = {m['Destination']:m for m in info['Mounts']}
        require(bool(extra)==(ROOT in mounts), 'Check application mount')
        if extra:
            require(config['volumes'][extra[1]]['name']==mounts[ROOT]['Name'], 'Volume drift')
        require(re.fullmatch('[a-zA-Z0-9_]+',db), 'Invalid DB name')
        require(re.search(r'\b'+re.escape(db)+r'\b',cli(web,'dbal:run-sql','SELECT DATABASE() AS db_name')), 'Wrong database')
        site = dict(index=index, path=path, config=config, dc=dc, names=names, services=services,
                    source=source, version=current, image=image, mounts=mounts, extra=extra, db=db, host=host)
        verify(site, current)
        site['pending'] = pending(web)
        sites.append(site)
    require(sites, 'Empty inventory')
    return sites


def plan(target):
    inv = json.loads(INVENTORY.read_text())
    sites = discover(inv, target)
    free = shutil.disk_usage('/var/lib/docker').free
    require(free > 3*1024**3, 'Less than 3 GiB free')
    return dict(target=target, freeMiB=free//1024**2, sites=[dict(index=s['index'], version=s['version'],
                source=s['source'], pending=len(s['pending'])) for s in sites])


def extract(ref, dest):
    run('docker','pull','--platform','linux/amd64',ref)
    immutable = json.loads(run('docker','image','inspect',ref))[0]['RepoDigests'][0].split('@')[1]
    container = run('docker','create','mautic/mautic@'+digest(immutable))
    try:
        dest.mkdir()
        run('docker','cp','-a',container+':'+ROOT+'/.',str(dest))
    finally:
        run('docker','rm','-v',container)
    return immutable


def delta(old, new, dest):
    dest.mkdir()
    changes = run('rsync','-aicn','--delete','--no-owner','--no-group','--exclude=/var/',
                  '--exclude=/config/','--out-format=%i|%n',str(new)+'/',str(old)+'/')
    updated, deleted = [], []
    for line in changes.splitlines():
        flags, name = line.split('|',1)
        if name.endswith('/'):
            continue
        require(not name.startswith(('/', '-')) and '..' not in Path(name).parts, 'Bad path')
        if flags.startswith('*deleting'):
            deleted.append(name)
        elif flags.startswith(('>f','cL','cf')) or flags[5]=='p':
            updated.append(name)
    with tarfile.open(dest/'app.tgz','w:gz') as archive:
        for name in updated:
            archive.add(new/name,arcname=name,recursive=False)
    (dest/'deleted').write_text(''.join(n+'\n' for n in deleted))
    print(len(updated),'updated files,',len(deleted),'removed files')
    print('Migration changes:',[n for n in updated+deleted if '/app/migrations/' in n])


def prepare(info):
    target = info['target']
    version(target)
    new = Path('new')
    tag = 'mautic/mautic:'+target+'-apache'
    source = extract(tag,new)
    print('Resolved',tag,source)
    require((new/EDITOR).stat().st_size>0, 'Release lacks compiled editor')
    sources = {digest(s['source']) for s in info['sites'] if s['version']!=target}
    for old in sorted(sources):
        folder = Path(old[7:])
        extract('mautic/mautic@'+old,folder)
        delta(folder,new,Path('bundle')/folder)
    (Path('bundle')/'release').write_text(source)


def backup(inv, site, folder):
    path = folder/'database.sql.gz'
    args = ['docker','exec',inv['database'],'sh','-ec',
            'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysqldump --single-transaction --quick --no-tablespaces '
            '--set-gtid-purged=OFF --routines --events "$1"','dump',site['db']]
    with path.open('xb') as dump:
        with sp.Popen(args,stdout=sp.PIPE) as proc:
            sp.run(['gzip','-1'],stdin=proc.stdout,stdout=dump,check=True)
            require(proc.wait()==0, 'Database dump failed')
    with gzip.open(path) as stream:
        tail = b''
        while block := stream.read(1024**2):
            tail = (tail+block)[-512:]
        require(b'-- Dump completed' in tail, 'Incomplete backup')
    run('tar','czf',str(folder/'config.tgz'),'-C',site['mounts'][ROOT+'/config']['Source'],'.')
    run('tar','tzf',str(folder/'config.tgz'))
    shutil.copy2(site['path'],folder/'original.json')


def replace(path, content):
    st = path.stat()
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        f.write(content)
        os.fchown(f.fileno(),st.st_uid,st.st_gid)
        os.fchmod(f.fileno(),st.st_mode & 0o777)
    os.replace(f.name,path)


def stage(site, release, target):
    files = Path(site['source'][7:]).resolve()
    image = 'local/mautic:'+target+'-'+release[7:19]
    recipe = f'''FROM {site['image']}
LABEL {LABEL}="{release}"
WORKDIR {ROOT}
RUN --mount=type=bind,target=/update set -eu; tar xzf /update/app.tgz; while IFS= read -r f; do rm -f -- "$f"; done < /update/deleted; rm -rf var/cache/prod; test -s {EDITOR}
'''
    run('docker','build','-t',image,'-f','-',str(files),data=recipe)
    for service in site['services']:
        site['config']['services'][service]['image'] = image
    if site['extra']:
        vol = site['config']['volumes'][site['extra'][1]]
        source = Path(site['mounts'][ROOT]['Source'])
        name = vol['name'].split('_update_')[0]+'_update_'+Path.cwd().name+'_'+str(site['index'])
        require(name not in run('docker','volume','ls','-q').splitlines(), 'Target volume exists')
        run('docker','volume','create',name)
        dest = Path(inspect(name)['Mountpoint'])
        # Preserve local plugins and any application-specific files.
        run('rsync','-a','--exclude=/var/cache/',str(source)+'/',str(dest)+'/')
        run('tar','xzf',str(files/'app.tgz'),'-C',str(dest))
        for entry in (files/'deleted').read_text().splitlines():
            path = dest/entry
            require(path.parent.resolve().is_relative_to(dest), 'Unsafe deletion')
            path.unlink(missing_ok=True)
        cache = dest/'var/cache'
        cache.mkdir(parents=True,exist_ok=True)
        os.chown(cache,33,33)
        vol['name'] = name
        site['sync'] = (source,dest)
def self_test():
    from unittest.mock import patch
    assert version('7.10.0') > version('7.9.9')
    for value in ('latest','7.0.1-rc','8.0.0','7.1.0;exit'):
        try:
            version(value)
        except RuntimeError:
            continue
        raise AssertionError(value)
    with tempfile.TemporaryDirectory() as tmp:
        old,new,dest = [Path(tmp)/name for name in ('old','new','out')]
        for tree in (old,new):
            tree.mkdir()
            (tree/'same').write_text('same')
            (tree/'changed').write_text(tree.name)
        (old/'removed').touch()
        (new/'added').touch()
        for name in ('config','var'):
            (new/name).mkdir()
            (new/name/'private').touch()
        delta(old,new,dest)
        assert (dest/'deleted').read_text().splitlines()==['removed']
        with tarfile.open(dest/'app.tgz') as archive:
            assert sorted(archive.getnames())==['added','changed']
        with patch(__name__+'.stage') as staging:
            update({},dict(index=1,version='7.1.0'),None,'7.1.0')
            staging.assert_not_called()
    print('Tests passed')




def update(inv, site, release, target):
    number = site['index']
    if site['version']==target:
        print('Site',number,'already verified at',target,flush=True)
        return
    folder = Path.cwd()/str(number)
    folder.mkdir()
    dc, services = site['dc'], site['services']
    path = site['path']
    original = path.read_bytes()
    require(json.loads(original)==site['config'], 'Compose changed during preflight')
    stage(site, release, target)
    require(shutil.disk_usage('/var/lib/docker').free>2*1024**3, 'Space reserve exhausted')
    candidate = json.dumps(site['config'], indent=2).encode()
    run(*dc[:-1],'-','--project-directory',str(path.parent),'config','--quiet',data=candidate.decode())
    require(path.read_bytes()==original, 'Concurrent edit')
    start = dc+['up','-d','--no-deps','--pull','never']
    migration_started = False
    try:
        print('Stopping site',number,'for consistent backup',flush=True)
        run(*dc,'stop',*reversed(services))
        backup(inv,site,folder)
        if 'sync' in site:
            src,dest = site['sync']
            run('rsync','-a','--delete','--exclude=/cache/',str(src/'var')+'/',str(dest/'var')+'/')
        require(path.read_bytes()==original,'Compose changed while stopped')
        replace(path,candidate)
        one = dc+['run','--rm','--no-deps','-T','--user','www-data','--entrypoint','php',services[0],ROOT+'/bin/console']
        result = run(*one,'--version','--no-ansi')
        require(re.search(r'Mautic '+re.escape(target)+r'(?:\s|$)',result),'Staged version mismatch')
        database = run(*one,'dbal:run-sql','SELECT DATABASE() AS db_name','-n')
        require(re.search(r'\b'+re.escape(site['db'])+r'\b',database),'Staged DB mismatch')
        run(*one,'doctrine:migrations:migrate','--help','--allow-no-migration','-n')
        print('Migrating site',number,flush=True)
        migration_started = True
        with (folder/'migration.log').open('x') as log:
            sp.run(one+['doctrine:migrations:migrate','--no-interaction','--allow-no-migration','--no-ansi'],
                   stdout=log,stderr=sp.STDOUT,check=True)
        run(*start,services[0])
        verify(dict(site,names=site['names'][:1]),target)
        remaining = pending(site['names'][0])
        print('Site',number,'pending before/after:',len(site['pending']),len(remaining),flush=True)
        if len(services)>1:
            run(*start,*services[1:])
        verify(site,target)
        print('Verified site',number,target,flush=True)
    except BaseException:
        if not migration_started:
            print('Restoring previous application before migration',flush=True)
            if path.read_bytes()==candidate:
                replace(path,original)
            require(path.read_bytes()==original,'Manual recovery required after concurrent edit')
            run(*start,*services)
            verify(site,site['version'])
        else:
            print('Migration attempted. Inspect private logs and backup before recovery.',flush=True)
        raise


def main():
    action,target = sys.argv[1:]
    version(target)
    if action=='test':
        self_test()
        return
    if action=='prepare':
        info=json.loads(Path('bundle/plan.json').read_text())
        require(info['target']==target,'Plan mismatch')
        prepare(info)
        return
    if action=='plan':
        print(json.dumps(plan(target)))
        return
    require(action=='deploy','Unknown command')
    inv=json.loads(INVENTORY.read_text())
    info=json.loads(Path('plan.json').read_text())
    require(info['target']==target,'Plan mismatch')
    sites=discover(inv,target)
    require([(s['version'],s['source']) for s in sites]==[(s['version'],s['source']) for s in info['sites']], 'Stale plan')
    release=digest(Path('release').read_text())
    for site in sites:
        update(inv,site,release,target)


if __name__=='__main__':
    main()
