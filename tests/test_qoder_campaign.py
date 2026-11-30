import asyncio

import httpx

from daily_checkin import qoder


def test_campaign_query_does_not_claim_without_daily_activity():
    methods = []

    def handle(request):
        methods.append(request.method)
        return httpx.Response(200, json={'campaigns': [{'campaignKey': 'welcome', 'claimStatus': 'CLAIMABLE'}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await qoder.checkin({'uid': 'u', 'token': 'test'}, client, claim=True)

    assert asyncio.run(run())['status'] == 'unknown'
    assert methods == ['GET']


def test_claim_requires_upstream_confirmation():
    methods = []

    def handle(request):
        methods.append(request.method)
        if request.method == 'GET':
            return httpx.Response(200, json={'campaigns': [{'campaignKey': 'daily', 'campaignId': 'a/b', 'claimStatus': 'CLAIMABLE'}]})
        assert request.url.raw_path.endswith(b'a%2Fb/claim')
        return httpx.Response(200, json={'success': True})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await qoder.checkin({'uid': 'u', 'token': 'test'}, client, claim=True)

    assert asyncio.run(run())['status'] == 'unknown'
    assert methods == ['GET', 'POST']
