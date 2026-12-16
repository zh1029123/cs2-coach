import httpx
import pytest
from cs2_coach.perfectworld import fetch_scores, PlatformError, match_id
from cs2_coach.service import read

SID='76561198000000001'
MATCH='PVP@9000000000000000002'
PLAYER={'steamid':SID,'k':12,'d':4,'a':7}
CONFIG={'token':'dummy-test-only','steamid':SID,'appversion':'3.5.4.172'}
INFO={'teams':[{'score':13},{'score':1}]}
RECORD={'matchId':MATCH,'playerId':SID,'kill':12,'death':4,'assist':7,'score1':13,'score2':1,'pwRating':1.38,'rating':8.88}


def test_platform_uses_pw_rating_and_never_ordinary_rating():
    seen=[]
    def handler(request):
        seen.append(request)
        return httpx.Response(200,json={'statusCode':0,'data':{'matchList':[RECORD]}})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        scores=fetch_scores(CONFIG,'9000000000000000002_0.zip',[PLAYER],INFO,client)
    assert scores[SID]['value']==1.38
    assert len(seen)==1 and seen[0].url.host=='api.wmpvp.com'
    assert 'dummy-test-only' not in str(scores)


@pytest.mark.parametrize('patch',[{'pwRating':None},{'playerId':'wrong'},{'kill':99},{'score1':12},{'pwRating':True}])
def test_platform_rejects_missing_or_mismatched_score(patch):
    transport=httpx.MockTransport(lambda r:httpx.Response(200,json={'statusCode':0,'data':{'matchList':[{**RECORD,**patch}]}}))
    with httpx.Client(transport=transport) as client, pytest.raises(PlatformError):
        fetch_scores(CONFIG,'9000000000000000002_0.dem',[PLAYER],INFO,client)


def test_platform_no_auth_no_request_and_bad_filename():
    with pytest.raises(PlatformError): match_id('renamed.zip')
    with pytest.raises(PlatformError): fetch_scores({**CONFIG,'token':''},'9000000000000000002.zip',[PLAYER],INFO)


def test_platform_auth_error_not_retried_or_exposed():
    seen=[]
    def handler(request):
        seen.append(1)
        return httpx.Response(200,json={'statusCode':90003,'errorMessage':'secret'})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client, pytest.raises(PlatformError,match='拒绝查询'):
        fetch_scores(CONFIG,'9000000000000000002.zip',[PLAYER],INFO,client)
    assert len(seen)==1
