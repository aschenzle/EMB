package em.external.it.pagopa.pn.dynamodb;

import org.evomaster.client.java.controller.ExternalSutController;
import org.evomaster.client.java.controller.api.dto.SutInfoDto;
import org.evomaster.client.java.controller.api.dto.auth.AuthenticationDto;
import org.evomaster.client.java.controller.problem.ProblemInfo;
import org.evomaster.client.java.controller.problem.RestProblem;
import org.evomaster.client.java.sql.DbSpecification;
import org.testcontainers.containers.Container;
import org.testcontainers.containers.GenericContainer;
import org.testcontainers.utility.MountableFile;
import software.amazon.awssdk.auth.credentials.AwsBasicCredentials;
import software.amazon.awssdk.auth.credentials.StaticCredentialsProvider;
import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.DeleteItemRequest;
import software.amazon.awssdk.services.dynamodb.model.PutItemRequest;
import software.amazon.awssdk.services.dynamodb.model.ScanRequest;

import java.io.IOException;
import java.io.InputStream;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/** Shared LocalStack and DynamoDB lifecycle for PagoPA REST benchmarks. */
public abstract class AbstractPagoPaDynamoDbController extends ExternalSutController {

    private final String appName;
    private final String initializedMessage;
    private final String packagePrefix;
    private final int sutPort;
    private final int timeoutSeconds;
    private final String jarLocation;
    private final GenericContainer<?> localstack;
    private final Map<String, List<Map<String, AttributeValue>>> initialItems = new LinkedHashMap<>();

    private DynamoDbClient dynamo;
    private String awsEndpoint;
    private String schemaLocation;

    /** Creates the common controller with application-specific process settings. */
    protected AbstractPagoPaDynamoDbController(int controllerPort, int sutPort, String jarLocation,
                                                  int timeoutSeconds, String java, String appName,
                                                  String initializedMessage, String packagePrefix, String services) {
        this.sutPort = sutPort;
        this.jarLocation = jarLocation;
        this.timeoutSeconds = timeoutSeconds;
        this.appName = appName;
        this.initializedMessage = initializedMessage;
        this.packagePrefix = packagePrefix;
        this.localstack = new GenericContainer<>("localstack/localstack:4.4")
                .withEnv("SERVICES", services)
                .withEnv("AWS_ACCESS_KEY_ID", "test")
                .withEnv("AWS_SECRET_ACCESS_KEY", "test")
                .withExposedPorts(4566)
                .withStartupTimeout(Duration.ofMinutes(3));
        setControllerPort(controllerPort);
        setJavaCommand(java);
    }

    /** Returns the service's HTTP port. */
    protected int sutPort() {
        return sutPort;
    }

    /** Returns the mapped LocalStack endpoint after startup. */
    protected String awsEndpoint() {
        return awsEndpoint;
    }

    /** Returns the running LocalStack container for service-specific setup. */
    protected GenericContainer<?> localstack() {
        return localstack;
    }

    /** Runs after the upstream initialization script, before the SUT starts. */
    protected void afterLocalStackInitialization() {
    }

    @Override
    public String[] getJVMParameters() {
        return new String[]{"-Daws.accessKeyId=test", "-Daws.secretAccessKey=test"};
    }

    @Override
    public String getBaseURL() {
        return "http://localhost:" + sutPort;
    }

    @Override
    public String getPathToExecutableJar() {
        return jarLocation;
    }

    @Override
    public String getLogMessageOfInitializedServer() {
        return initializedMessage;
    }

    @Override
    public long getMaxAwaitForInitializationInSeconds() {
        return timeoutSeconds;
    }

    @Override
    public void preStart() {
        localstack.start();
        awsEndpoint = "http://" + localstack.getHost() + ":" + localstack.getMappedPort(4566);
        runUpstreamInitialization();
        afterLocalStackInitialization();
        dynamo = DynamoDbClient.builder()
                .endpointOverride(URI.create(awsEndpoint))
                .region(Region.US_EAST_1)
                .credentialsProvider(StaticCredentialsProvider.create(AwsBasicCredentials.create("test", "test")))
                .build();
        for (String table : dynamo.listTables().tableNames()) {
            initialItems.put(table, scanAll(table));
        }
    }

    @Override
    public void postStart() {
    }

    @Override
    public void resetStateOfSUT() {
        for (Map.Entry<String, List<Map<String, AttributeValue>>> entry : initialItems.entrySet()) {
            String table = entry.getKey();
            List<String> keys = new ArrayList<>();
            dynamo.describeTable(r -> r.tableName(table)).table().keySchema()
                    .forEach(key -> keys.add(key.attributeName()));
            for (Map<String, AttributeValue> item : scanAll(table)) {
                Map<String, AttributeValue> key = new HashMap<>();
                for (String name : keys) {
                    key.put(name, item.get(name));
                }
                dynamo.deleteItem(DeleteItemRequest.builder().tableName(table).key(key).build());
            }
            for (Map<String, AttributeValue> item : entry.getValue()) {
                dynamo.putItem(PutItemRequest.builder().tableName(table).item(item).build());
            }
        }
    }

    @Override
    public void preStop() {
    }

    @Override
    public void postStop() {
        if (dynamo != null) {
            dynamo.close();
            dynamo = null;
        }
        localstack.stop();
    }

    @Override
    public String getPackagePrefixesToCover() {
        return packagePrefix;
    }

    @Override
    public ProblemInfo getProblemInfo() {
        return new RestProblem(schemaLocation(), null);
    }

    @Override
    public SutInfoDto.OutputFormat getPreferredOutputFormat() {
        return SutInfoDto.OutputFormat.JAVA_JUNIT_5;
    }

    @Override
    public List<AuthenticationDto> getInfoForAuthentication() {
        return null;
    }

    @Override
    public List<DbSpecification> getDbSpecifications() {
        return null;
    }

    @Override
    public Object getDynamoDbConnection() {
        return dynamo;
    }

    /** Executes the upstream test table and queue setup with container-local addresses. */
    private void runUpstreamInitialization() {
        try (InputStream in = getClass().getResourceAsStream("/init-localstack.sh")) {
            if (in == null) {
                throw new IllegalStateException("Missing LocalStack initialization script");
            }
            String script = new String(in.readAllBytes(), StandardCharsets.UTF_8)
                    .replace("\r\n", "\n")
                    .replace("--profile default", "")
                    .replace("http://localstack:4566", "http://localhost:4566")
                    .replace("KeyType=SORT", "KeyType=RANGE");
            Path file = Files.createTempFile(appName + "-init", ".sh");
            try {
                Files.writeString(file, script);
                localstack.copyFileToContainer(MountableFile.forHostPath(file), "/tmp/init.sh");
                Container.ExecResult result = localstack.execInContainer("sh", "/tmp/init.sh");
                if (result.getExitCode() != 0 || result.getStdout().contains("An error occurred")) {
                    throw new IllegalStateException("LocalStack setup failed: " + result.getStdout() + result.getStderr());
                }
            } finally {
                Files.deleteIfExists(file);
            }
        } catch (IOException e) {
            throw new IllegalStateException("Cannot prepare LocalStack", e);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new IllegalStateException("LocalStack setup interrupted", e);
        }
    }

    /** Reads every page so a reset handles large test runs. */
    private List<Map<String, AttributeValue>> scanAll(String table) {
        List<Map<String, AttributeValue>> items = new ArrayList<>();
        Map<String, AttributeValue> startKey = null;
        do {
            ScanRequest.Builder scan = ScanRequest.builder().tableName(table);
            if (startKey != null && !startKey.isEmpty()) {
                scan.exclusiveStartKey(startKey);
            }
            var page = dynamo.scan(scan.build());
            items.addAll(page.items());
            startKey = page.lastEvaluatedKey();
        } while (startKey != null && !startKey.isEmpty());
        return items;
    }

    /** Materializes the OpenAPI files next to each other for local reference resolution. */
    private synchronized String schemaLocation() {
        if (schemaLocation == null) {
            try {
                Path dir = Files.createTempDirectory(appName + "-openapi");
                for (String name : List.of(appName + ".yaml")) {
                    try (InputStream in = getClass().getResourceAsStream("/" + name)) {
                        if (in == null) {
                            throw new IllegalStateException("Missing OpenAPI resource: " + name);
                        }
                        Files.copy(in, dir.resolve(name));
                    }
                    dir.resolve(name).toFile().deleteOnExit();
                }
                dir.toFile().deleteOnExit();
                schemaLocation = dir.resolve(appName + ".yaml").toUri().toString();
            } catch (IOException e) {
                throw new IllegalStateException("Cannot extract OpenAPI resources", e);
            }
        }
        return schemaLocation;
    }
}
