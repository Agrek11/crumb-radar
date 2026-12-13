import importlib.util
import unittest
from unittest.mock import patch

from classifiers import create_classifier, register_classifier
from classifiers.base import ClassificationResult
from scan import annotate_classification

HAS_TYPESAFE_SDK = importlib.util.find_spec("typesafe_sdk") is not None


class FakeClassifier:
    provider = "fake"

    def __init__(self, marker="ok"):
        self.marker = marker

    def classify(self, issue):
        return ClassificationResult(
            label="relevant", confidence=0.99, provider=self.provider,
            details={"marker": self.marker},
        )


class ClassifierAdapterTests(unittest.TestCase):
    def test_registry_creates_registered_adapter(self):
        register_classifier("test_fake", FakeClassifier)
        classifier = create_classifier("test_fake", {"marker": "works"})
        result = classifier.classify({"title": "cache bug"})
        self.assertEqual(result.label, "relevant")
        self.assertEqual(result.details["marker"], "works")

    def test_unknown_provider_fails_clearly(self):
        with self.assertRaisesRegex(ValueError, "Unknown classifier provider"):
            create_classifier("missing_provider")

    @unittest.skipIf(HAS_TYPESAFE_SDK, "optional typesafe-sdk is installed")
    def test_missing_provider_sdk_fails_with_install_hint(self):
        with self.assertRaisesRegex(ValueError, "requirements-classifier.txt"):
            create_classifier("typesafe_jev")

    @unittest.skipUnless(HAS_TYPESAFE_SDK, "optional typesafe-sdk is not installed")
    def test_jev_adapter_maps_typed_choice(self):
        from classifiers.typesafe_jev import TypeSafeJevClassifier

        class Answer:
            choice = "uncertain"
            confidence = 0.72

        class Response:
            choices = {"triage": Answer()}
            model = "jev-test"

        class Client:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def system_one(self, **kwargs):
                self.kwargs = kwargs
                return Response()

        with patch.dict("os.environ", {"TYPESAFE_API_KEY": "test-key"}), \
             patch("classifiers.typesafe_jev.TypeSafeClient", return_value=Client()):
            result = TypeSafeJevClassifier(model="jev-test").classify(
                {"repo": "acme/project", "title": "Cache issue", "body": "Details"}
            )
        self.assertEqual(result.label, "uncertain")
        self.assertEqual(result.confidence, 0.72)
        self.assertEqual(result.model, "jev-test")


    def test_noise_annotation_does_not_change_eligibility(self):
        class NoiseClassifier:
            provider = "fake"

            def classify(self, issue):
                return ClassificationResult(
                    label="noise", confidence=0.99, provider=self.provider
                )

        issue = {"eligible": True, "exclusion_reasons": []}
        annotate_classification(issue, NoiseClassifier())
        self.assertEqual(issue["classification"]["label"], "noise")
        self.assertTrue(issue["eligible"])
        self.assertEqual(issue["exclusion_reasons"], [])

    def test_classifier_error_fails_open(self):
        class BrokenClassifier:
            provider = "broken"

            def classify(self, issue):
                raise RuntimeError("provider unavailable")

        issue = {"eligible": True, "exclusion_reasons": []}
        annotate_classification(issue, BrokenClassifier())
        self.assertEqual(issue["classification"]["status"], "error")
        self.assertTrue(issue["eligible"])


if __name__ == "__main__":
    unittest.main()
