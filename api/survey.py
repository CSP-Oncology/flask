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

# Dropdown and checkbox questions are not sentences, so they are never scored.
# Every other question in SurveyResponse.QUESTIONS (the text boxes) is.
CHOICE_FIELDS = {"fit_goals", "easy_fun", "enjoy", "features", "features_other"}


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
    # Use the same keys the admin page shows, so the two always line up
    data["sentiment"] = {
        key: label_sentiment(answers[key])
        for key in SurveyResponse.QUESTIONS
        if key not in CHOICE_FIELDS
        and isinstance(answers.get(key), str) and answers[key].strip()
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