""" In the Media API: outside coverage of Sesh (model/media.py), shown on the site's News page

GET  /api/media             approved items, newest first; ?kind=video (or article, paper...) and ?limit=N
POST /api/media             Admin: add a link by hand {url, kind?, title?, summary?, date?}
PUT  /api/media/<id>        Admin: {status: approved | pending | hidden}
POST /api/media/sync        Admin: search every source now; says how many it found and how many were new
"""
from flask import Blueprint, jsonify, request
from flask_restful import Api, Resource

from __init__ import db
from api.jwt_authorize import token_required
from model.media import KINDS, STATUSES, MediaItem, from_link, save, sync_media, sync_status


media_api = Blueprint('media_api', __name__, url_prefix='/api/media')
api = Api(media_api)


def newest_first(query):
    return query.order_by(MediaItem._published.desc(), MediaItem.id.desc())


class MediaAPI:
    class _List(Resource):
        def get(self):
            query = MediaItem.query.filter_by(_status='approved')
            kind = request.args.get('kind', '')
            if kind:
                if kind not in KINDS:
                    return {"message": f"kind must be one of: {', '.join(KINDS)}"}, 400
                query = query.filter_by(_kind=kind)
            try:
                limit = int(request.args.get('limit', 0))
            except ValueError:
                return {"message": "limit must be a number"}, 400
            query = newest_first(query)
            if limit > 0:
                query = query.limit(limit)
            return jsonify({"items": [item.read() for item in query.all()], "kinds": KINDS,
                            "last_synced": sync_status()["last_synced"]})

        @token_required("Admin")
        def post(self):
            body = request.get_json(silent=True) or {}
            try:
                data = from_link(body.get('url', ''), body.get('kind', ''), body.get('title', ''),
                                 body.get('summary', ''), body.get('date', ''))
            except ValueError as error:
                return {"message": str(error)}, 400
            return save([data], status='approved')[0].read_admin(), 201

    class _Item(Resource):
        @token_required("Admin")
        def put(self, item_id):
            item = db.session.get(MediaItem, item_id)
            if item is None:
                return {"message": "No such item"}, 404
            status = (request.get_json(silent=True) or {}).get('status')
            if status not in STATUSES:
                return {"message": f"status must be one of: {', '.join(STATUSES)}"}, 400
            item._status = status
            db.session.commit()
            return item.read_admin()

    class _Sync(Resource):
        @token_required("Admin")
        def post(self):
            status = sync_media()
            return {"message": f"Found {status['found']} items", "scraped_count": status["found"],
                    "new_saved_count": status.get("added", 0), "errors": status["errors"],
                    "last_synced": status["last_synced"]}

    api.add_resource(_List, '')
    api.add_resource(_Item, '/<int:item_id>')
    api.add_resource(_Sync, '/sync')
