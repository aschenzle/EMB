package em.external.it.pagopa.pn.mandate;

import em.external.it.pagopa.pn.dynamodb.AbstractPagoPaDynamoDbController;
import org.evomaster.client.java.controller.InstrumentedSutStarter;
import org.testcontainers.containers.Container;
import org.testcontainers.utility.MountableFile;

import java.io.IOException;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;

/** Runs the upstream pn-mandate service against an isolated LocalStack instance. */
public class ExternalEvoMasterController extends AbstractPagoPaDynamoDbController {

    private static final String CSCA_BUCKET = "pn-runtime-environment-variables-eu-south-1-830192246553";
    private static final String CSCA_KEY = "pn-mandate/csca-masterlist/new_IT_MasterListCSCA.zip";

    /** Starts the controller from the benchmark runner jar. */
    public static void main(String[] args) {
        int controllerPort = args.length > 0 ? Integer.parseInt(args[0]) : 40100;
        int sutPort = args.length > 1 ? Integer.parseInt(args[1]) : 12345;
        String jar = args.length > 2 ? args[2] : "cs/rest/pn-mandate/target/pn-mandate-sut.jar";
        int timeout = args.length > 3 ? Integer.parseInt(args[3]) : 180;
        String java = args.length > 4 ? args[4] : "java";
        ExternalEvoMasterController controller = new ExternalEvoMasterController(controllerPort, sutPort, jar, timeout, java);
        controller.setNeedsJdk17Options(true);
        new InstrumentedSutStarter(controller).start();
    }

    /** Creates a controller with explicit process settings. */
    public ExternalEvoMasterController(int controllerPort, int sutPort, String jarLocation, int timeoutSeconds, String java) {
        super(controllerPort, sutPort, jarLocation, timeoutSeconds, java,
                "pn-mandate", "Started MandateApplication in",
                "it.pagopa.pn.mandate.,it.pagopa.pn.ciechecker.",
                "dynamodb,sqs,ssm,s3");
    }

    @Override
    public String[] getInputParameters() {
        return new String[]{
                "--server.port=" + sutPort(),
                "--spring.config.additional-location=classpath:/benchmark/application.properties",
                "--logging.config=classpath:logback-base.xml",
                "--pn.middleware.init.aws=true",
                "--aws.profile-name=",
                "--spring.cloud.aws.credentials.profile-name=",
                "--spring.cloud.aws.credentials.profile.name=",
                "--spring.cloud.aws.credentials.access-key=test",
                "--spring.cloud.aws.credentials.secret-key=test",
                "--aws.region-code=us-east-1",
                "--spring.cloud.aws.region.static=us-east-1",
                "--aws.endpoint-url=" + awsEndpoint(),
                "--spring.cloud.aws.endpoint=" + awsEndpoint(),
                "--spring.cloud.aws.sqs.endpoint=" + awsEndpoint()
        };
    }

    @Override
    protected void afterLocalStackInitialization() {
        try (InputStream in = getClass().getResourceAsStream("/new_IT_MasterListCSCA.zip")) {
            if (in == null) {
                throw new IllegalStateException("Missing CSCA masterlist zip resource");
            }
            Path tmpZip = Files.createTempFile("new_IT_MasterListCSCA", ".zip");
            try {
                Files.copy(in, tmpZip, StandardCopyOption.REPLACE_EXISTING);
                localstack().copyFileToContainer(MountableFile.forHostPath(tmpZip), "/tmp/new_IT_MasterListCSCA.zip");
            } finally {
                Files.deleteIfExists(tmpZip);
            }

            Container.ExecResult mb = localstack().execInContainer("awslocal", "s3", "mb", "s3://" + CSCA_BUCKET);
            if (mb.getExitCode() != 0 && !mb.getStderr().contains("BucketAlreadyOwnedByYou")) {
                throw new IllegalStateException("S3 bucket creation failed: " + mb.getStdout() + mb.getStderr());
            }

            Container.ExecResult cp = localstack().execInContainer("awslocal", "s3", "cp",
                    "/tmp/new_IT_MasterListCSCA.zip",
                    "s3://" + CSCA_BUCKET + "/" + CSCA_KEY);
            if (cp.getExitCode() != 0) {
                throw new IllegalStateException("S3 CSCA zip upload failed: " + cp.getStdout() + cp.getStderr());
            }
        } catch (IOException e) {
            throw new IllegalStateException("Cannot upload CSCA masterlist zip to LocalStack S3", e);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new IllegalStateException("LocalStack S3 initialization interrupted", e);
        }
    }
}
