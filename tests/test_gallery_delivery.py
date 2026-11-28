import json
from pathlib import Path
import unittest


TEMPLATE = Path(__file__).resolve().parents[1] / "config/media/photo-submissions.template.json"
GALLERY_CONDITION = "GalleryDeliveryEnabled"
DISTRIBUTION_ARN = {
    "Fn::Sub": "arn:${AWS::Partition}:cloudfront::${AWS::AccountId}:distribution/${GalleryDistribution}"
}
VARIANT_PATHS = ("submissions/derived/*", "submissions/transcode-output/*")


class GalleryDeliveryTemplateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = json.loads(TEMPLATE.read_text(encoding="utf-8"))
        cls.resources = cls.template["Resources"]
        cls.distribution = cls.resources["GalleryDistribution"]["Properties"]["DistributionConfig"]

    def test_delivery_requires_explicit_activation_and_a_key_group(self):
        parameters = self.template["Parameters"]
        self.assertEqual("false", parameters["EnableGalleryDelivery"]["Default"])
        self.assertEqual("", parameters["GalleryTrustedKeyGroupId"]["Default"])
        enabled = {"Fn::Equals": [{"Ref": "EnableGalleryDelivery"}, "true"]}
        self.assertEqual(enabled, self.template["Conditions"][GALLERY_CONDITION])
        rule = self.template["Rules"]["RequireGalleryTrustedKeyGroup"]
        self.assertEqual(enabled, rule["RuleCondition"])
        self.assertEqual(
            {"Fn::Not": [{"Fn::Equals": [{"Ref": "GalleryTrustedKeyGroupId"}, ""]}]},
            rule["Assertions"][0]["Assert"],
        )
        for resource in self.resources.values():
            if resource["Type"].startswith("AWS::CloudFront::"):
                self.assertEqual(GALLERY_CONDITION, resource["Condition"])
        self.assertEqual(GALLERY_CONDITION, self.template["Outputs"]["GalleryMediaOrigin"]["Condition"])

    def test_distribution_requires_signatures_and_forwards_only_the_version_query(self):
        origin, = self.distribution["Origins"]
        self.assertEqual({"Fn::Sub": "${BucketName}.s3.${AWS::Region}.${AWS::URLSuffix}"}, origin["DomainName"])
        self.assertEqual({"Fn::GetAtt": ["GalleryOriginAccessControl", "Id"]}, origin["OriginAccessControlId"])
        access = self.resources["GalleryOriginAccessControl"]["Properties"]["OriginAccessControlConfig"]
        self.assertEqual("s3", access["OriginAccessControlOriginType"])
        self.assertEqual("always", access["SigningBehavior"])
        self.assertEqual("sigv4", access["SigningProtocol"])
        behavior = self.distribution["DefaultCacheBehavior"]
        self.assertEqual(origin["Id"], behavior["TargetOriginId"])
        self.assertEqual("https-only", behavior["ViewerProtocolPolicy"])
        self.assertEqual([{"Ref": "GalleryTrustedKeyGroupId"}], behavior["TrustedKeyGroups"])
        self.assertEqual(["GET", "HEAD"], behavior["AllowedMethods"])
        self.assertEqual("4135ea2d-6df8-44a3-9df3-4b5a84be39ad", behavior["CachePolicyId"])
        self.assertEqual({"Ref": "GalleryOriginRequestPolicy"}, behavior["OriginRequestPolicyId"])
        request = self.resources["GalleryOriginRequestPolicy"]["Properties"]["OriginRequestPolicyConfig"]
        self.assertEqual(
            {"QueryStringBehavior": "whitelist", "QueryStrings": ["versionId"]}, request["QueryStringsConfig"]
        )
        self.assertEqual({"CookieBehavior": "none"}, request["CookiesConfig"])
        self.assertEqual({"HeaderBehavior": "none"}, request["HeadersConfig"])
        self.assertNotIn("CacheBehaviors", self.distribution)
        self.assertNotIn("Logging", self.distribution)
        self.assertNotIn("RealtimeLogConfigArn", behavior)

        self.assertEqual({"Ref": "GalleryResponseHeadersPolicy"}, behavior["ResponseHeadersPolicyId"])
        response = self.resources["GalleryResponseHeadersPolicy"]["Properties"]["ResponseHeadersPolicyConfig"]
        self.assertIn(
            {"Header": "Cache-Control", "Override": True, "Value": "no-store"},
            response["CustomHeadersConfig"]["Items"],
        )
        cors = response["CorsConfig"]
        self.assertEqual({"Items": {"Ref": "UiOrigins"}}, cors["AccessControlAllowOrigins"])
        self.assertEqual({"Items": ["Range"]}, cors["AccessControlAllowHeaders"])
        self.assertEqual({"Items": ["GET", "HEAD"]}, cors["AccessControlAllowMethods"])
        self.assertFalse(cors["AccessControlAllowCredentials"])

    def test_only_the_distribution_can_use_the_gallery_grants_for_final_variants(self):
        bucket = self.resources["MediaBucket"]["Properties"]
        encryption, = bucket["BucketEncryption"]["ServerSideEncryptionConfiguration"]
        self.assertFalse(encryption["BucketKeyEnabled"])
        self.assertTrue(all(bucket["PublicAccessBlockConfiguration"].values()))
        self.assertEqual({"Status": "Enabled"}, bucket["VersioningConfiguration"])

        read = self.gallery_statement("MediaBucketPolicy", "PolicyDocument", "ReadGalleryVariantVersions")
        decrypt = self.gallery_statement("MediaEncryptionKey", "KeyPolicy", "DecryptGalleryVariants")
        for statement in (read, decrypt):
            self.assertEqual("Allow", statement["Effect"])
            self.assertEqual({"Service": "cloudfront.amazonaws.com"}, statement["Principal"])
            self.assertEqual({"aws:SourceArn": DISTRIBUTION_ARN}, statement["Condition"]["ArnEquals"])
        self.assertEqual("s3:GetObjectVersion", read["Action"])
        self.assertEqual([{"Fn::Sub": "${MediaBucket.Arn}/" + path} for path in VARIANT_PATHS], read["Resource"])
        self.assertEqual("kms:Decrypt", decrypt["Action"])
        self.assertEqual("*", decrypt["Resource"])
        self.assertEqual(
            [{"Fn::Sub": "arn:${AWS::Partition}:s3:::${BucketName}/" + path} for path in VARIANT_PATHS],
            decrypt["Condition"]["StringLike"]["kms:EncryptionContext:aws:s3:arn"],
        )

    def gallery_statement(self, resource, policy, sid):
        statements = self.resources[resource]["Properties"][policy]["Statement"]
        branch, = (
            statement["Fn::If"] for statement in statements
            if "Fn::If" in statement and statement["Fn::If"][1].get("Sid") == sid
        )
        condition, enabled, disabled = branch
        self.assertEqual(GALLERY_CONDITION, condition)
        self.assertEqual({"Ref": "AWS::NoValue"}, disabled)
        return enabled
