"""Stage4 metadata contract guard; real PG/MinIO/Render exercised by QA separately."""
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid1, uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from workshop_api.preview_views import ORTHOGONAL_VIEWS, PREVIEW_VIEWS
from workshop_api.v23_platform.metadata import (
    AssetAddress,
    AssetDetailAddress,
    ConfigUpsert,
    _check_new_request,
    _config_item,
    _library_extras,
    _library_meta,
    _manifest_views,
    _metadata,
    _replay,
    _rig_meta,
)


def desc(key, mime):
    return {'key':key,'contentType':mime,'bytes':24,'sha256':'0'*64,'etag':'opaque'}


def row(names=PREVIEW_VIEWS):
    keys = {v:f'model/{v}.png' for v in names}
    return dict(id=uuid4(), kind='single', source='upload', name='SINGLE-test',
                format='glb', revision=0, editable=True, created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC), model_key='model/model.glb', preview_keys=keys,
                file_manifest={'model':desc('model/model.glb','model/gltf-binary'),
                               **{v:desc(k,'image/png') for v,k in keys.items()}},
                dimensions={},joint_preset={})


@pytest.mark.parametrize('names',[ORTHOGONAL_VIEWS,PREVIEW_VIEWS])
def test_manifest_contract_and_list_fail_closed(names):
    r=row(names)
    assert _manifest_views(r, strict=True)==list(names)
    assert _metadata(r,detail=True)['availableViews']==list(names)
    r['file_manifest']['front']['key']='another/object.png'
    assert _metadata(r)['availableViews']==[]
    with pytest.raises(HTTPException) as e:
        _metadata(r,detail=True)
    assert e.value.status_code==502


@pytest.mark.parametrize('change',[{'key':'model/model.glb'},{'contentType':'application/json'},
                                   {'etag':''},{'bytes':False},{'sha256':'X'*64}])
def test_invalid_preview_descriptor(change):
    r=row()
    r['file_manifest']['iso'].update(change)
    assert _manifest_views(r)==[]
    with pytest.raises(HTTPException):
        _manifest_views(r,strict=True)


def test_public_config_projection_and_ids():
    config={'id':uuid4(),'config_group':'vendor','config_key':'safe','value_json':{'displayName':'A','secret':'do-not-leak'},
            'deleted_at':None,'revision':0}
    assert _config_item(config,public=True)['value']=={'displayName':'A'}
    assert _config_item(config)['value']['secret']=='do-not-leak'
    ident=uuid4()
    body=ConfigUpsert(group='vendor',displayName='A',requestId=str(ident))
    _check_new_request(body)
    for value in (str(ident).upper(), str(uuid1())):
        body=ConfigUpsert(group='vendor',displayName='A',requestId=value)
        with pytest.raises(HTTPException):
            _check_new_request(body)
    old=ConfigUpsert(group='vendor',displayName='A',requestId=str(uuid1()))
    receipt={'last_mutation_id':old.requestId,'last_mutation_actor':'a','last_mutation_fingerprint':'fp','last_mutation_result':{'id':'old'}}
    assert _replay(receipt,old,SimpleNamespace(nt='a'),'fp')=={'id':'old'}
    with pytest.raises(HTTPException):
        _replay(receipt,old,SimpleNamespace(nt='b'),'fp')


def test_unlisted_flag_does_not_enter_editor_schema():
    raw={'assetId':str(uuid4()),'source':'library','includeUnlisted':True}
    assert AssetDetailAddress(**raw).includeUnlisted
    with pytest.raises(ValidationError):
        AssetAddress(**raw)


def test_private_native_metadata_and_extra_roles():
    r=row()
    r['extra_files']=[{**desc('model/metadata.json','application/json'),'role':'metadata'}]
    assert list(_library_extras(r,required=True))==['metadata']
    native={'format':'glb','dimensions_mm':[1,2,3],'rig':None,'render_model':None,
            'secret':'must not project'}
    assert _library_meta(json.dumps(native),'glb')=={'dimensionsMm':[1,2,3],'links':[], 'controls':[], 'jointPreset':{}}
    for change in [{'dimensions_mm':[1,0,3]},{'rig':{}},{'format':'zip'}, {'approximate':True}]:
        with pytest.raises(HTTPException):
            _library_meta(json.dumps(native|change),'glb')
    with pytest.raises(HTTPException):
        _library_meta('{"format":"glb","format":"glb"}','glb')
    r['extra_files'].append(r['extra_files'][0])
    with pytest.raises(HTTPException):
        _library_extras(r,required=True)
    c={'name':'joint','type':'revolute','lower':-1,'upper':1,'default':0}
    assert _rig_meta({'links':['base'],'controls':[c]},{'joint':.5})['jointPreset']=={'joint':.5}
    with pytest.raises(HTTPException):
        _rig_meta({'links':['base'],'controls':[c]},{'joint':2})
    with pytest.raises(HTTPException):
        _rig_meta({'links':['base'],'controls':[c]},{'secret':0})
