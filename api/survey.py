""" Survey API: the site's feedback survey (same pattern as api/contact.py) """
from flask import Blueprint, request, jsonify
from flask_restful import Api, Resource
from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer

from api.jwt_authorize import token_required, current_user_or_none
from model.survey import SurveyResponse


survey_api = Blueprint('survey_api', __name__, url_prefix='/api')
api = Api(survey_api)

# Created once when the server starts, then reused for every response
analyzer = SentimentIntensityAnalyzer()

# The free-text questions worth scoring (names match the form fields)
TEXT_FIELDS = ["easier_changes", "accuracy", "motivation", "passion", "notes"]


def label_sentiment(text):
    """ Turn a piece of text into a score (-1 to 1) and a label """
    score = analyzer.polarity_scores(text)["compound"]
    if score >= 0.05:
        label = "positive"
    elif score <= -0.05:
        label = "negative"
    else:
        label = "neutral"
    return {"score": round(score, 2), "label": label}


def add_sentiment(data):
    """ Add a "sentiment" entry for each text answer in one response """
    # Answers may be nested under "answers" or sit at the top level,
    # depending on what SurveyResponse.read() returns
    answers = data.get("answers")
    if not isinstance(answers, dict):
        answers = data
    data["sentiment"] = {
        field: label_sentiment(answers[field])
        for field in TEXT_FIELDS
        if isinstance(answers.get(field), str) and answers[field].strip()
    }
    return data


class SurveyAPI:
    class _CRUD(Resource):
        def post(self):
            """ Send survey answers {fit_goals, easy_fun, enjoy, ...}; anyone can respond """
            body = request.get_json(silent=True) or {}
            if not isinstance(body, dict) or not SurveyResponse.clean(body):
                return {"message": "Please answer the survey questions"}, 400
            SurveyResponse(body, current_user_or_none()).create()
            return {"message": "Thanks for your feedback!"}, 201

        @token_required("Admin")
        def get(self):
            """ Admin only: every response, newest first, plus the question labels and sentiment """
            responses = SurveyResponse.query.order_by(SurveyResponse.created_at.desc()).all()
            return jsonify({
                "questions": [{"key": k, "label": v} for k, v in SurveyResponse.QUESTIONS.items()],
                "responses": [add_sentiment(r.read()) for r in responses],
            })

    api.add_resource(_CRUD, '/survey')